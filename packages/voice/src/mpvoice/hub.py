"""Voice copilot hub: event bus, fail-closed approval gate, and the mandatory two-step readback state machine.

Invariants:
- Tier 2 (or unclassifiable) PermissionRequests never become remotely decidable: the hook returns
  ``{}`` immediately and only an announcement is published.
- With no voice client online, PermissionRequest returns ``{}`` without waiting.
- Tier 1 requests wait a grace period for the terminal, are dismissed by PostToolUse, and fall back
  to the terminal (``{}``) at the approval timeout; nothing is ever allowed by default.
- Writes are split into stage (frozen target, readback text, short TTL) and commit; the single-use
  authority is ``drafts.VoiceHub`` so a draft is dispatched at most once.
"""

from __future__ import annotations

import asyncio
import collections
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import os
import time
from typing import Any, Literal
import uuid

from mpvoice.classify import _TIER1_QUESTION_TOOLS, normalize_question_answers
from mpvoice.drafts import VoiceHub
from mpvoice.messages import VoiceMessages
from mpvoice.sessions import SessionSnapshotter

_LOG = logging.getLogger(__name__)

PRIO_QUESTION = 1
PRIO_PERMISSION = 2
PRIO_FAILURE = 3
PRIO_INFO = 4
DEFAULT_GRACE_S = 8.0
DEFAULT_APPROVAL_TIMEOUT_S = 110.0
DEFAULT_DRAFT_TTL_S = 90.0
MAX_EVENTS_HISTORY = 200
DEDUPE_WINDOW_S = 12.0
MAX_MESSAGE_CHARS = 4000

Listener = Callable[[dict[str, Any]], Awaitable[None] | None]
Classifier = Callable[[str, dict[str, Any], str], dict[str, Any]]
Sanitizer = Callable[..., str]
DeliveryMode = Literal["inbox", "tmux", "auto"]
_DRAFT_KINDS = {"message": "message", "tier1_allow": "tier1_approval", "tier1_deny": "tier1_approval",
                "ask_user_answer": "answer"}


@dataclass(frozen=True, slots=True)
class ApprovalIntent:
    """Typed approval staging request shared by Copilot WS and generic HTTP callers."""

    kind: Literal["tier1_approval", "answer"]
    approval_id: str; decision: str = ""; deny_message: str = ""; answers: Any = None


@dataclass(frozen=True, slots=True)
class PreparedApproval:
    """Validated approval binding ready to stage and settle once."""

    approval_id: str; kind: Literal["tier1_approval", "answer"]
    action_kind: Literal["tier1_allow", "tier1_deny", "ask_user_answer"]
    decision: str; deny_message: str = ""
    updated_input: dict[str, Any] | None = None; answers: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ApprovalReject:
    """Typed rejection produced by ``prepare_approval`` for transport-specific error presentation."""

    code: str; detail: str


@dataclass(frozen=True, slots=True)
class DraftCommitOutcome:
    """Result of claiming a ledger draft and applying its effect."""

    ok: bool; draft_id: str; kind: str = ""; target_ref: str = ""
    error_code: str = ""; detail: str = ""; value: Any = None


def prepare_approval(intent: ApprovalIntent, pending: PendingApproval | None) -> PreparedApproval | ApprovalReject:
    """Validate an approval or AskUserQuestion intent against a pending approval without mutating state."""
    ap_id = str(intent.approval_id or "").strip()
    if intent.kind == "tier1_approval":
        verdict = str(intent.decision or "").strip().lower()
        if verdict not in ("allow", "deny"):
            return ApprovalReject("invalid_decision", "tier1_approval requires explicit approval_decision ('allow' or 'deny').")
        if pending is None or pending.resolved:
            return ApprovalReject("approval_gone", "Tier-2 or unknown approvals cannot be staged by voice.")
        if pending.tier != 1:
            return ApprovalReject("tier2_forbidden", "Tier-2 or unknown approvals cannot be staged by voice.")
        if pending.tool_name in _TIER1_QUESTION_TOOLS and verdict == "allow":
            return ApprovalReject("question_cannot_allow", "AskUserQuestion cannot be allowed via tier1_approval; use kind='answer' with answers.")
        return PreparedApproval(ap_id or pending.approval_id, "tier1_approval",
                                "tier1_allow" if verdict == "allow" else "tier1_deny",
                                verdict, str(intent.deny_message or "").strip()[:200])
    if pending is None or pending.resolved:
        return ApprovalReject("approval_gone", "Target approval is not an active Tier-1 AskUserQuestion.")
    if pending.tier != 1 or pending.tool_name not in _TIER1_QUESTION_TOOLS:
        return ApprovalReject("not_question", "Target approval is not an active Tier-1 AskUserQuestion.")
    if not isinstance(intent.answers, dict) or not intent.answers:
        return ApprovalReject("invalid_answers_shape", "AskUserQuestion answers must be a non-empty mapping.")
    if not isinstance(pending.tool_input.get("questions"), list) or not pending.tool_input["questions"]:
        return ApprovalReject("questions_missing", "Pending AskUserQuestion is missing valid questions.")
    try:
        normalized = normalize_question_answers(pending.tool_input, intent.answers)
    except ValueError as exc:
        return ApprovalReject("answers_unmatched", str(exc))
    return PreparedApproval(ap_id or pending.approval_id, "answer", "ask_user_answer", "allow",
                            updated_input={**pending.tool_input, "answers": normalized}, answers=normalized)


@dataclass
class VoiceEvent:
    """One announcement on the voice event bus (legacy wire shape via ``to_dict``)."""

    event_id: str
    priority: int
    kind: str
    sid: str
    session_name: str
    project: str
    headline: str
    detail: str = ""
    approval_id: str = ""
    tier: int = 0
    created_at: float = field(default_factory=time.time)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event for ``{"type": "event"}`` frames."""
        return {
            "event_id": self.event_id, "priority": self.priority, "kind": self.kind, "sid": self.sid,
            "session_name": self.session_name, "project": self.project, "headline": self.headline,
            "detail": self.detail, "approval_id": self.approval_id, "tier": self.tier,
            "created_at": self.created_at, "meta": self.meta,
        }


@dataclass
class PendingApproval:
    """A Tier 1 PermissionRequest waiting for the terminal or a confirmed voice decision."""

    approval_id: str
    sid: str
    session_name: str
    project: str
    tool_name: str
    tool_input: dict[str, Any]
    tier: int
    kind: str
    reason: str
    summary: str
    created_at: float
    expires_at: float
    future: asyncio.Future[dict[str, Any]]
    announced: bool = False
    resolved: bool = False
    resolution: str = ""

    def to_public(self) -> dict[str, Any]:
        """Serialize without the future for state snapshots and events."""
        return {
            "approval_id": self.approval_id, "sid": self.sid, "session_name": self.session_name,
            "project": self.project, "tool_name": self.tool_name, "tier": self.tier, "kind": self.kind,
            "reason": self.reason, "summary": self.summary,
            "questions": self.tool_input.get("questions") if self.tool_name == "AskUserQuestion" else None,
            "created_at": self.created_at, "expires_at": self.expires_at, "announced": self.announced,
            "resolved": self.resolved,
        }


@dataclass
class StagedAction:
    """Readback projection of one staged draft; dispatch authority lives in ``drafts.VoiceHub``."""

    draft_id: str
    action_kind: str
    sid: str
    session_name: str
    readback_text: str
    payload: dict[str, Any]
    created_at: float
    expires_at: float
    expected_pid: int | None = None
    expected_identity: str | None = None
    approval_id: str = ""
    status: str = "pending"
    error: str = ""

    def to_public(self, now: float) -> dict[str, Any]:
        """Serialize for ``{"type": "draft"}`` frames and state snapshots."""
        return {
            "draft_id": self.draft_id, "action_kind": self.action_kind, "sid": self.sid,
            "session_name": self.session_name, "readback_text": self.readback_text,
            "approval_id": self.approval_id, "created_at": self.created_at, "expires_at": self.expires_at,
            "ttl_remaining_s": max(0.0, self.expires_at - now), "status": self.status, "error": self.error,
        }


class MessageDeliverer:
    """Session message transport: verify at stage time, deliver at commit time."""

    def __init__(
        self,
        *,
        mode: DeliveryMode,
        claude_dir: os.PathLike[str] | str,
        tmux_socket: str,
        tmux_bin: str = "tmux",
        verify_inbox: Callable[[Any, dict[str, Any]], str] | None = None,
        deliver_inbox: Callable[..., Any] | None = None,
        deliver_pane: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        from mptranscripts.inbox import deliver_inbox_message, verify_inbox_registration
        from mpvoice.sessions import deliver_to_tmux_pane

        self.mode = mode
        self._claude_dir = claude_dir
        self._tmux_socket = tmux_socket
        self._tmux_bin = tmux_bin
        self._verify_inbox = verify_inbox or verify_inbox_registration
        self._deliver_inbox = deliver_inbox or deliver_inbox_message
        self._deliver_pane = deliver_pane or deliver_to_tmux_pane

    def channel(self, sess: dict[str, Any]) -> str:
        """Return ``inbox``, ``tmux``, or "" for the channel this mode would use for ``sess``."""
        if self.mode in ("inbox", "auto") and sess.get("has_inbox"):
            return "inbox"
        if self.mode in ("tmux", "auto") and sess.get("pane_id"):
            return "tmux"
        return ""

    def verify(self, sess: dict[str, Any], channel: str) -> str:
        """Freeze the delivery identity: inbox process start time, or the pane ID."""
        if channel == "inbox":
            return self._verify_inbox(self._claude_dir, {"pid": sess.get("pid"), "sessionId": sess["sid"]})
        return str(sess.get("pane_id") or "")

    def deliver(self, sess: dict[str, Any], channel: str, text: str, message_id: str, *, expected_identity: str | None) -> dict[str, Any]:
        """Send ``text`` over the frozen channel; raise on any identity drift."""
        if channel == "inbox":
            row = {"pid": sess.get("pid"), "sessionId": sess["sid"]}
            self._deliver_inbox(self._claude_dir, row, text, message_id, expected_start=expected_identity)
            return {"transport": "inbox"}
        pane = str(sess.get("pane_id") or "")
        if expected_identity and pane != expected_identity:
            raise RuntimeError("tmux_pane_changed_before_send")
        return self._deliver_pane(self._tmux_socket, pane, text, tmux_bin=self._tmux_bin)


class CopilotHub:
    """Process-wide voice hub: publishes events, gates approvals, and stages/commits readback drafts."""

    def __init__(
        self,
        drafts: VoiceHub,
        snapshotter: SessionSnapshotter,
        deliverer: MessageDeliverer,
        classify: Classifier,
        messages: VoiceMessages,
        sanitize: Sanitizer,
        *,
        workspace_root: str,
        grace_s: float = DEFAULT_GRACE_S,
        approval_timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S,
        draft_ttl_s: float = DEFAULT_DRAFT_TTL_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if grace_s < 0 or approval_timeout_s <= 0 or draft_ttl_s <= 0:
            raise ValueError("grace must be nonnegative; approval timeout and draft TTL must be positive.")
        self.drafts = drafts
        self.snapshotter = snapshotter
        self._deliverer = deliverer
        self._classify = classify
        self._msg = messages
        self._sanitize = sanitize
        self._root = workspace_root
        self.grace_s = float(grace_s)
        self.approval_timeout_s = float(approval_timeout_s)
        self.draft_ttl_s = float(draft_ttl_s)
        self._clock = clock
        self._listeners: dict[str, Listener] = {}
        self._events: collections.deque[VoiceEvent] = collections.deque(maxlen=MAX_EVENTS_HISTORY)
        self._dedupe: dict[str, float] = {}
        self.approvals: dict[str, PendingApproval] = {}
        self._staged: dict[str, StagedAction] = {}
        self._scoped_targets: dict[tuple[str, str], str] = {}
        self._approval_bindings: dict[tuple[str, str], PreparedApproval] = {}
        self._commit_lock = asyncio.Lock()
        self.focused_sid = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @property
    def messages(self) -> VoiceMessages:
        """Return the active localized catalog."""
        return self._msg

    # -- clients and broadcast -------------------------------------------------

    def register_listener(self, client_key: str, listener: Listener) -> None:
        """Attach a client frame listener (called on the event loop)."""
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self._listeners[client_key] = listener

    def unregister_listener(self, client_key: str) -> None:
        """Detach a client; with no client left every waiting approval falls back to the terminal."""
        self._listeners.pop(client_key, None)
        if not self._listeners:
            for item in list(self.approvals.values()):
                if not item.resolved and not item.future.done():
                    item.resolved = True
                    item.resolution = "clients_disconnected"
                    item.future.set_result({})

    @property
    def has_active_clients(self) -> bool:
        """Report whether at least one voice client is connected."""
        return bool(self._listeners)

    @property
    def client_count(self) -> int:
        """Return the number of connected voice clients."""
        return len(self._listeners)

    def _spawn(self, loop: asyncio.AbstractEventLoop, coro: Any) -> None:
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def broadcast(self, frame: dict[str, Any]) -> None:
        """Deliver one frame to every listener; thread-safe via the recorded loop."""
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
            self._loop = running
        except RuntimeError:
            running = None
        for listener in list(self._listeners.values()):
            if running is not None:
                result = listener(frame)
                if asyncio.iscoroutine(result):
                    self._spawn(running, result)
            elif self._loop is not None and not self._loop.is_closed():
                def _schedule(cb: Listener = listener, payload: dict[str, Any] = frame) -> None:
                    result = cb(payload)
                    if asyncio.iscoroutine(result) and self._loop is not None:
                        self._spawn(self._loop, result)

                self._loop.call_soon_threadsafe(_schedule)

    def _is_duplicate(self, key: str, now: float) -> bool:
        if now - self._dedupe.get(key, -1e18) < DEDUPE_WINDOW_S:
            return True
        self._dedupe[key] = now
        if len(self._dedupe) > 256:
            cutoff = now - DEDUPE_WINDOW_S * 4
            self._dedupe = {k: v for k, v in self._dedupe.items() if v >= cutoff}
        return False

    def publish_event(self, event: VoiceEvent, *, dedupe_key: str = "") -> bool:
        """Record and broadcast an event unless the dedupe key fired within 12 s."""
        if dedupe_key and self._is_duplicate(dedupe_key, self._clock()):
            return False
        self._events.append(event)
        if event.sid:
            self.focused_sid = event.sid
        self.broadcast({"type": "event", "event": event.to_dict()})
        return True

    def _event(self, priority: int, kind: str, sid: str, name: str, project: str, headline: str, **extra: Any) -> VoiceEvent:
        return VoiceEvent(uuid.uuid4().hex[:10], priority, kind, sid, name, project, headline, created_at=self._clock(), **extra)

    # -- snapshots -------------------------------------------------------------

    def _clear_staged_slot(self, client_key: str, expected_draft_id: str) -> None:
        current = self._staged.get(client_key)
        if current is not None and current.draft_id == expected_draft_id:
            self._staged.pop(client_key, None)

    def _clear_private_draft_state(self, scope: str, draft_id: str) -> None:
        key = (scope, draft_id)
        self._scoped_targets.pop(key, None)
        self._approval_bindings.pop(key, None)

    def _draft_is_pending(self, draft_id: str) -> bool:
        return any(item["draft_id"] == draft_id for item in self.drafts.snapshot()["drafts"])

    def _approval_reject_message(self, kind: Literal["tier1_approval", "answer"], reject: ApprovalReject) -> str:
        msg = self._msg
        table = {
            "invalid_decision": msg.error_decision,
            "approval_gone": msg.error_question_gone if kind == "answer" else msg.error_approval_gone,
            "tier2_forbidden": msg.error_tier2_stage,
            "question_cannot_allow": msg.error_question_allow,
            "not_question": msg.error_not_question,
            "invalid_answers_shape": msg.error_answers_shape,
            "questions_missing": msg.error_questions_missing,
        }
        return table.get(reject.code, msg.error_answers_unmatched)

    def stage_scoped_draft(
        self, scope: str, kind: Literal["message", "tier1_approval", "answer"], target_ref: str,
        summary: str, payload: Any, *, ttl_seconds: float = 60.0, binding: PreparedApproval | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Stage a draft in ``self.drafts`` and attach private scope target/approval metadata."""
        effective_ttl = ttl_seconds
        if binding is not None and (pending := self.approvals.get(binding.approval_id)) is not None:
            effective_ttl = min(effective_ttl, max(0.001, pending.expires_at - self._clock()))
        draft_id, readback = self.drafts.stage_draft(kind, target_ref, summary, payload, ttl_seconds=effective_ttl)
        self._scoped_targets[(scope, draft_id)] = target_ref
        if binding is not None:
            self._approval_bindings[(scope, draft_id)] = binding
        return draft_id, readback

    def cancel_scoped_draft(self, scope: str, draft_id: str) -> bool:
        """Cancel a scoped draft in ``self.drafts`` and retire its private metadata."""
        did = str(draft_id or "").strip()
        canceled = self.drafts.cancel_draft(did)
        if canceled or not self._draft_is_pending(did):
            self._clear_private_draft_state(scope, did)
        return canceled

    def settle_approval(
        self, binding: PreparedApproval, *, dismiss_reason: str | None = None,
        resolution: str | None = None, include_deny_interrupt: bool = True,
    ) -> tuple[bool, str, PendingApproval | None]:
        """Revalidate and resolve a Tier-1 PendingApproval future at most once, then broadcast dismissal."""
        item = self.approvals.get(binding.approval_id)
        if item is None or item.resolved or item.future.done():
            return False, "approval_handled", None
        if item.tier != 1:
            return False, "tier2_commit", None
        if binding.action_kind == "ask_user_answer":
            if not isinstance(binding.updated_input, dict) or not binding.updated_input.get("answers"):
                return False, "answers_missing", None
            decision: dict[str, Any] = {"behavior": "allow", "updatedInput": binding.updated_input}
        elif binding.action_kind == "tier1_allow":
            if item.tool_name in _TIER1_QUESTION_TOOLS:
                return False, "question_needs_answers", None
            decision = {"behavior": "allow"}
        elif binding.action_kind == "tier1_deny":
            decision = {"behavior": "deny", "message": binding.deny_message or self._msg.default_deny_message}
            if include_deny_interrupt:
                decision["interrupt"] = False
        else:
            return False, "unsupported_approval", None
        item.resolved, item.resolution = True, (resolution if resolution is not None else binding.action_kind)
        item.future.set_result({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}})
        self.broadcast({"type": "approval_dismissed", "approval_ids": [item.approval_id],
                        "reason": dismiss_reason if dismiss_reason is not None else binding.action_kind})
        return True, "", item

    async def commit_draft(
        self, scope: str, draft_id: str, fresh_target: str | None,
        effect: Callable[[str, str, Any, PreparedApproval | None], Awaitable[DraftCommitOutcome] | DraftCommitOutcome],
    ) -> DraftCommitOutcome:
        """Atomically claim a scoped draft in ``self.drafts`` once and run ``effect`` outside the ledger lock."""
        did = str(draft_id or "").strip()
        if not did:
            return DraftCommitOutcome(ok=False, draft_id="", error_code="missing_draft_id")
        key = (scope, did)
        stored_target = self._scoped_targets.get(key)
        expected = fresh_target if fresh_target is not None else stored_target
        if expected is None or (stored_target is not None and (type(expected) is not str or stored_target != expected)):
            if not self._draft_is_pending(did):
                self._clear_private_draft_state(scope, did)
            return DraftCommitOutcome(ok=False, draft_id=did, error_code="draft_unavailable_or_target_mismatch")
        try:
            kind, target_ref, payload = self.drafts.claim_draft(did, fresh_target_ref=expected)
        except PermissionError:
            if not self._draft_is_pending(did):
                self._clear_private_draft_state(scope, did)
            return DraftCommitOutcome(ok=False, draft_id=did, error_code="draft_unavailable_or_target_mismatch")
        self._scoped_targets.pop(key, None)
        result = effect(kind, target_ref, payload, self._approval_bindings.pop(key, None))
        return await result if asyncio.iscoroutine(result) else result

    def expire_stale_drafts(self) -> None:
        """Drop expired readback drafts (consuming their authority) and broadcast ``draft: null``."""
        now = self._clock()
        for key, draft in list(self._staged.items()):
            if draft.status == "pending" and now >= draft.expires_at:
                draft.status = "expired"
                self._clear_staged_slot(key, draft.draft_id)
                self.cancel_scoped_draft(f"copilot:{key}", draft.draft_id)
                self.broadcast({"type": "draft", "draft": None, "reason": "expired"})

    def get_state_snapshot(self, *, client_key: str = "default") -> dict[str, Any]:
        """Return the legacy ``state`` object (sessions, approvals, active draft, recent events); run off-loop."""
        self.expire_stale_drafts()
        sessions = self.snapshotter.list_sessions(pending_approvals=self.approvals)
        draft = self._staged.get(client_key)
        return {
            "active_clients": len(self._listeners),
            "focused_sid": self.focused_sid,
            "sessions": sessions,
            "pending_approvals": [a.to_public() for a in self.approvals.values() if not a.resolved],
            "active_draft": draft.to_public(self._clock()) if draft and draft.status == "pending" else None,
            "recent_events": [e.to_dict() for e in list(self._events)[-20:]],
        }

    def _session_label(self, sid: str, cwd: str) -> tuple[str, str]:
        proj = os.path.basename(cwd.rstrip("/")) if cwd else ""
        if sid:
            rec = self.snapshotter.read_live_session_files().get(sid)
            if rec and rec.get("name"):
                return str(rec["name"]), proj or str(rec["name"])
        fallback_name = proj or (sid[:8] if sid else self._msg.label_unknown_session)
        return fallback_name, proj or (sid[:8] if sid else self._msg.label_unknown_project)

    # -- hooks -----------------------------------------------------------------

    async def handle_hook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle a Claude Code hook payload (PostToolUse, PermissionRequest, Stop, StopFailure, SubagentStop)."""
        if not isinstance(payload, dict):
            return {}
        event = str(payload.get("hook_event_name") or "").strip()
        sid = str(payload.get("session_id") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        if event == "PostToolUse":
            self.dismiss_approvals_for_session(sid, str(payload.get("tool_name") or ""))
            return {}
        if event == "PermissionRequest":
            return await self._handle_permission_request(payload)
        if event not in ("Stop", "StopFailure", "SubagentStop"):
            return {}
        loop = asyncio.get_running_loop()
        name, proj = await loop.run_in_executor(None, self._session_label, sid, cwd)
        msg = self._msg
        clean = self._sanitize
        if event == "Stop":
            if payload.get("stop_hook_active"):
                return {}
            last = str(payload.get("last_assistant_message") or "").strip()
            if payload.get("background_tasks"):
                self.publish_event(
                    self._event(PRIO_INFO, "stop_waiting_bg", sid, name, proj, msg.headline_stop_waiting_bg.format(session=name),
                                detail=clean(last, max_chars=240)),
                    dedupe_key=f"stop_bg:{sid}",
                )
                return {}
            fallback = (msg.headline_stop_with_message.format(session=name, message=clean(last, max_chars=100))
                        if last else msg.headline_stop.format(session=name))
            if last and self.has_active_clients:
                headline = await loop.run_in_executor(None, self.snapshotter.summarize_headline, last, fallback)
            else:
                headline = clean(fallback, max_chars=160)
            self.publish_event(
                self._event(PRIO_INFO, "stop", sid, name, proj, headline, detail=clean(last, max_chars=360)),
                dedupe_key=f"stop:{sid}",
            )
            return {}
        if event == "StopFailure":
            err = str(payload.get("error") or payload.get("error_details") or msg.default_stop_error)
            self.publish_event(
                self._event(PRIO_FAILURE, "stop_failure", sid, name, proj,
                            clean(msg.headline_stop_failure.format(session=name, error=err), max_chars=160),
                            detail=clean(str(payload.get("last_assistant_message") or err), max_chars=360)),
                dedupe_key=f"stop_fail:{sid}",
            )
            return {}
        agent = str(payload.get("agent_type") or msg.default_agent)
        last = str(payload.get("last_assistant_message") or "").strip()
        self.publish_event(
            self._event(PRIO_INFO, "subagent_stop", sid, name, proj,
                        clean(msg.headline_subagent_stop.format(session=name, agent=agent, message=last[:80]), max_chars=150),
                        detail=clean(last, max_chars=300)),
            dedupe_key=f"subagent:{sid}:{payload.get('agent_id') or ''}",
        )
        return {}

    def ingest_push_bridge(self, event: dict[str, str]) -> None:
        """Republish a delivered bell/notify push as a voice announcement (notifications ring listener)."""
        source, title, body = event.get("source", "bell"), event.get("title", ""), event.get("body", "")
        proj, win, sid = event.get("proj", ""), event.get("win", ""), event.get("sid", "")
        name = win or (os.path.basename(proj.rstrip("/")) if proj else "") or (sid[:8] if sid else self._msg.label_session)
        text = self._sanitize(f"{title}: {body}" if title else body, max_chars=180)
        priority = PRIO_PERMISSION if any(w in text.lower() for w in self._msg.push_attention_words) else PRIO_INFO
        self.publish_event(
            self._event(priority, f"push_{source}", sid, name, os.path.basename(proj.rstrip("/")) if proj else name,
                        text or self._msg.headline_push_fallback.format(session=name)),
            dedupe_key=f"push:{sid or proj or win}:{priority}",
        )

    def dismiss_approvals_for_session(self, sid: str, tool_name: str = "") -> None:
        """PostToolUse: the terminal handled it, so release matching approvals with ``{}``."""
        if not sid:
            return
        dismissed = []
        for aid, item in list(self.approvals.items()):
            if item.sid != sid or item.resolved or (tool_name and item.tool_name and item.tool_name != tool_name):
                continue
            item.resolved = True
            item.resolution = "answered_in_terminal"
            if not item.future.done():
                item.future.set_result({})
            dismissed.append(aid)
        if dismissed:
            self.broadcast({"type": "approval_dismissed", "approval_ids": dismissed, "reason": "answered_in_terminal"})

    def _tier2_event(self, sid: str, name: str, proj: str, cls: dict[str, Any], tool_name: str) -> None:
        headline = self._sanitize(self._msg.headline_tier2.format(session=name, summary=cls["summary"]), max_chars=180)
        self.publish_event(
            self._event(PRIO_PERMISSION, "permission_tier2", sid, name, proj, headline,
                        detail=self._sanitize(cls["reason"], max_chars=240), tier=2,
                        meta={"tool_name": tool_name, "summary": cls["summary"]}),
            dedupe_key=f"tier2:{sid}:{tool_name}:{cls['summary'][:40]}",
        )

    async def _handle_permission_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        sid = str(payload.get("session_id") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        tool_name = str(payload.get("tool_name") or "").strip()
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        cls = self._classify(tool_name, tool_input, cwd)
        tier = int(cls["tier"])
        if not self.has_active_clients:
            if tier != 1:
                name = os.path.basename(cwd.rstrip("/")) if cwd else (sid[:8] or self._msg.label_session)
                self._tier2_event(sid, name, name, cls, tool_name)
            return {}
        loop = asyncio.get_running_loop()
        name, proj = await loop.run_in_executor(None, self._session_label, sid, cwd)
        if payload.get("agent_id") or payload.get("parent_session_id") or payload.get("is_subagent"):
            self.publish_event(
                self._event(PRIO_PERMISSION, "subagent_permission_terminal_only", sid, name, proj,
                            self._sanitize(self._msg.headline_subagent_permission.format(session=name, tool=tool_name), max_chars=160),
                            tier=2),
                dedupe_key=f"subperm:{sid}:{tool_name}",
            )
            return {}
        if tier != 1:
            self._tier2_event(sid, name, proj, cls, tool_name)
            return {}
        now = self._clock()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        item = PendingApproval(
            f"ap_{uuid.uuid4().hex[:8]}", sid, name, proj, tool_name, tool_input, 1, cls["kind"], cls["reason"],
            cls["summary"], now, now + self.approval_timeout_s, future,
        )
        self.approvals[item.approval_id] = item
        try:
            if self.grace_s > 0:
                try:
                    return await asyncio.wait_for(asyncio.shield(future), timeout=self.grace_s)
                except TimeoutError:
                    pass
            if item.resolved or future.done():
                return future.result() if future.done() else {}
            item.announced = True
            if tool_name == "AskUserQuestion":
                questions = tool_input.get("questions") or []
                first = questions[0] if questions and isinstance(questions[0], dict) else {}
                labels = [str(o.get("label") or "") for o in (first.get("options") or []) if isinstance(o, dict) and o.get("label")]
                options = self._msg.headline_question_options.format(options=self._msg.option_separator.join(labels[:4])) if labels else ""
                headline = self._sanitize(
                    self._msg.headline_question.format(session=name, question=first.get("question") or cls["summary"], options=options),
                    max_chars=220,
                )
                kind, priority = "ask_user_question", PRIO_QUESTION
            else:
                headline = self._sanitize(self._msg.headline_tier1.format(session=name, summary=cls["summary"]), max_chars=180)
                kind, priority = "permission_tier1", PRIO_PERMISSION
            self.publish_event(self._event(
                priority, kind, sid, name, proj, headline, detail=self._sanitize(cls["reason"], max_chars=200),
                approval_id=item.approval_id, tier=1, meta={"tool_name": tool_name, "approval": item.to_public()},
            ))
            remaining = max(1.0, item.expires_at - self._clock())
            try:
                return await asyncio.wait_for(asyncio.shield(future), timeout=remaining)
            except TimeoutError:
                item.resolved = True
                item.resolution = "timeout_fallback_terminal"
                self.broadcast({"type": "approval_dismissed", "approval_ids": [item.approval_id], "reason": "timeout"})
                return {}
        finally:
            item.resolved = True
            self.approvals.pop(item.approval_id, None)

    # -- staging ---------------------------------------------------------------

    def _store(
        self,
        client_key: str,
        draft: StagedAction,
        target_ref: str,
        *,
        binding: PreparedApproval | None = None,
    ) -> dict[str, Any]:
        scope = f"copilot:{client_key}"
        previous = self._staged.pop(client_key, None)
        if previous is not None and previous.status == "pending":
            self.cancel_scoped_draft(scope, previous.draft_id)
        ttl = max(0.001, draft.expires_at - draft.created_at)
        draft_id, _ = self.stage_scoped_draft(
            scope,
            _DRAFT_KINDS[draft.action_kind],
            target_ref,
            draft.readback_text,
            {"action_kind": draft.action_kind, **draft.payload},
            ttl_seconds=ttl,
            binding=binding,
        )
        draft.draft_id = draft_id
        self._staged[client_key] = draft
        public = draft.to_public(self._clock())
        self.broadcast({"type": "draft", "draft": public})
        return {"ok": True, "draft": public, "readback_text": draft.readback_text}

    def stage_message(self, sid_or_name: str, text: str, *, client_key: str = "default") -> dict[str, Any]:
        """Stage 1: freeze the target session and message and produce the readback (nothing is sent)."""
        msg = self._msg
        self.expire_stale_drafts()
        body = str(text or "").strip()
        if not body:
            return {"ok": False, "error": msg.error_empty_message}
        if len(body) > MAX_MESSAGE_CHARS:
            return {"ok": False, "error": msg.error_message_too_long}
        sess = self.snapshotter.resolve_session(sid_or_name, pending_approvals=self.approvals)
        if sess is None:
            return {"ok": False, "error": msg.error_session_not_found.format(query=sid_or_name)}
        channel = self._deliverer.channel(sess)
        if not channel:
            template = msg.error_no_pane if self._deliverer.mode == "tmux" else msg.error_no_inbox
            return {"ok": False, "error": template.format(session=sess["name"])}
        if sess["state"] in ("blocked", "waiting_approval"):
            return {"ok": False, "error": msg.error_session_blocked.format(
                session=sess["name"], pending=sess["pending_tool"] or msg.default_pending)}
        try:
            identity = self._deliverer.verify(sess, channel)
        except Exception as exc:
            return {"ok": False, "error": msg.error_inbox_verify.format(error=exc)}
        warning = msg.readback_bypass_warning if sess.get("permission_mode") == "bypassPermissions" else ""
        readback = self._sanitize(msg.readback_message.format(session=sess["name"], text=body, warning=warning), max_chars=360)
        now = self._clock()
        draft = StagedAction(
            "", "message", sess["sid"], sess["name"], readback,
            {"text": body, "cwd": sess.get("cwd") or "", "channel": channel}, now, now + self.draft_ttl_s,
            expected_pid=sess.get("pid"), expected_identity=identity,
        )
        return self._store(client_key, draft, sess["sid"])

    def stage_tier1_approval(self, approval_id: str, decision: str, *, deny_message: str = "", client_key: str = "default") -> dict[str, Any]:
        """Stage 1 for a Tier 1 permission decision; Tier 2 and unknown IDs are refused."""
        msg = self._msg
        self.expire_stale_drafts()
        item = self.approvals.get(approval_id)
        prepared = prepare_approval(
            ApprovalIntent(kind="tier1_approval", approval_id=approval_id, decision=decision, deny_message=deny_message),
            item,
        )
        if isinstance(prepared, ApprovalReject):
            return {"ok": False, "error": self._approval_reject_message("tier1_approval", prepared)}
        assert item is not None
        verb = msg.verb_allow if prepared.decision == "allow" else msg.verb_deny
        readback = self._sanitize(msg.readback_approval.format(verb=verb, session=item.session_name, summary=item.summary), max_chars=260)
        now = self._clock()
        draft = StagedAction(
            "", prepared.action_kind, item.sid, item.session_name, readback,
            {"decision": prepared.decision, "deny_message": prepared.deny_message}, now,
            min(item.expires_at, now + self.draft_ttl_s), approval_id=approval_id,
        )
        return self._store(client_key, draft, approval_id, binding=prepared)

    def stage_answer(self, approval_id: str, answers: dict[str, Any], *, client_key: str = "default") -> dict[str, Any]:
        """Stage 1 for an AskUserQuestion answer with a valid ``updatedInput.answers``."""
        msg = self._msg
        self.expire_stale_drafts()
        item = self.approvals.get(approval_id)
        prepared = prepare_approval(
            ApprovalIntent(kind="answer", approval_id=approval_id, answers=answers),
            item,
        )
        if isinstance(prepared, ApprovalReject):
            return {"ok": False, "error": self._approval_reject_message("answer", prepared)}
        assert item is not None and prepared.answers is not None and prepared.updated_input is not None
        pairs = msg.answer_pair_separator.join(msg.answer_pair.format(question=k[:30], answer=v) for k, v in prepared.answers.items())
        readback = self._sanitize(msg.readback_answer.format(session=item.session_name, pairs=pairs), max_chars=300)
        now = self._clock()
        draft = StagedAction(
            "", "ask_user_answer", item.sid, item.session_name, readback,
            {"updated_input": prepared.updated_input, "answers": prepared.answers}, now,
            min(item.expires_at, now + self.draft_ttl_s), approval_id=approval_id,
        )
        return self._store(client_key, draft, approval_id, binding=prepared)

    def cancel_action(self, draft_id: str = "", *, client_key: str = "default") -> dict[str, Any]:
        """Cancel the client's pending draft (optionally only if ``draft_id`` matches)."""
        draft = self._staged.get(client_key)
        if draft is None:
            return {"ok": True, "cancelled": False, "detail": self._msg.detail_no_draft}
        if draft_id and draft.draft_id != draft_id:
            return {"ok": False, "error": self._msg.error_draft_mismatch}
        draft.status = "cancelled"
        self._clear_staged_slot(client_key, draft.draft_id)
        self.cancel_scoped_draft(f"copilot:{client_key}", draft.draft_id)
        self.broadcast({"type": "draft", "draft": None, "reason": "cancelled"})
        return {"ok": True, "cancelled": True, "draft_id": draft.draft_id}

    async def commit_action(self, draft_id: str, *, client_key: str = "default") -> dict[str, Any]:
        """Stage 2: consume the frozen draft exactly once, re-verify the target, then deliver or decide."""
        msg = self._msg
        scope = f"copilot:{client_key}"
        async with self._commit_lock:
            self.expire_stale_drafts()
            if not draft_id:
                return {"ok": False, "error": msg.error_missing_draft_id}
            draft = self._staged.get(client_key)
            if draft is None or draft.draft_id != draft_id:
                return {"ok": False, "error": msg.error_draft_missing}
            if draft.status != "pending":
                return {"ok": False, "error": msg.error_draft_state.format(status=draft.status)}
            if self._clock() >= draft.expires_at:
                draft.status = "expired"
                self._clear_staged_slot(client_key, draft.draft_id)
                self.cancel_scoped_draft(scope, draft.draft_id)
                self.broadcast({"type": "draft", "draft": None, "reason": "expired"})
                return {"ok": False, "error": msg.error_draft_expired}
            target_ref = draft.sid if draft.action_kind == "message" else draft.approval_id

            async def _apply(_kind: str, _target: str, _payload: Any, binding: PreparedApproval | None) -> DraftCommitOutcome:
                draft.status = "sending"
                try:
                    if draft.action_kind == "message":
                        res = await self._commit_message(draft)
                    elif draft.action_kind in ("tier1_allow", "tier1_deny", "ask_user_answer"):
                        res = self._commit_approval(draft, binding=binding)
                    else:
                        res = {"ok": False, "error": msg.error_unknown_action.format(kind=draft.action_kind)}
                except Exception as exc:
                    _LOG.warning("Voice draft delivery failed: %s", type(exc).__name__)
                    return DraftCommitOutcome(False, draft_id, _kind, _target, "delivery_exception", str(exc),
                                              {"ok": False, "error": msg.error_delivery.format(error=exc)})
                return DraftCommitOutcome(bool(res.get("ok")), draft_id, _kind, _target,
                                          detail="" if res.get("ok") else str(res.get("error") or ""), value=res)

            outcome = await self.commit_draft(scope, draft_id, target_ref, _apply)
            if outcome.error_code in ("draft_unavailable_or_target_mismatch", "delivery_exception"):
                if outcome.error_code == "delivery_exception":
                    draft.status, draft.error = "failed", outcome.detail
                self._clear_staged_slot(client_key, draft.draft_id)
                self.broadcast({"type": "draft", "draft": None, "reason": "failed"})
                return outcome.value if outcome.error_code == "delivery_exception" else {"ok": False, "error": msg.error_draft_replayed}
            result = outcome.value
            draft.status, draft.error = ("sent", "") if result.get("ok") else ("failed", str(result.get("error") or ""))
            self._clear_staged_slot(client_key, draft.draft_id)
            self.broadcast({"type": "draft", "draft": None, "reason": draft.status})
            return result

    async def _commit_message(self, draft: StagedAction) -> dict[str, Any]:
        msg = self._msg
        loop = asyncio.get_running_loop()
        sess = await loop.run_in_executor(None, lambda: self.snapshotter.resolve_session(draft.sid, pending_approvals=self.approvals))
        if sess is None or sess["sid"] != draft.sid:
            return {"ok": False, "error": msg.error_session_offline.format(session=draft.session_name)}
        if sess["state"] in ("blocked", "waiting_approval"):
            return {"ok": False, "error": msg.error_session_blocked_now.format(session=draft.session_name)}
        if draft.expected_pid is not None and sess.get("pid") != draft.expected_pid:
            return {"ok": False, "error": msg.error_session_restarted.format(session=draft.session_name)}
        message_id = str(uuid.uuid4())
        channel = str(draft.payload.get("channel") or "inbox")
        delivered = await loop.run_in_executor(
            None,
            lambda: self._deliverer.deliver(sess, channel, str(draft.payload.get("text") or ""), message_id,
                                            expected_identity=draft.expected_identity),
        )
        return {
            "ok": True, "action_kind": "message", "sid": draft.sid, "session_name": draft.session_name,
            "msg_id": message_id, "transport": delivered.get("transport", channel),
            "spoken_result": msg.spoken_sent.format(session=draft.session_name),
        }

    def _commit_approval(self, draft: StagedAction, *, binding: PreparedApproval | None = None) -> dict[str, Any]:
        msg = self._msg
        if binding is None:
            if draft.action_kind == "ask_user_answer":
                upd = draft.payload.get("updated_input")
                binding = PreparedApproval(draft.approval_id, "answer", "ask_user_answer", "allow",
                                           updated_input=upd if isinstance(upd, dict) else None)
            elif draft.action_kind in ("tier1_allow", "tier1_deny"):
                binding = PreparedApproval(draft.approval_id, "tier1_approval", draft.action_kind,
                                           "allow" if draft.action_kind == "tier1_allow" else "deny",
                                           deny_message=str(draft.payload.get("deny_message") or ""))
            else:
                return {"ok": False, "error": msg.error_unsupported_approval.format(kind=draft.action_kind)}
        ok, err_code, item = self.settle_approval(binding, include_deny_interrupt=True)
        if not ok or item is None:
            err_map = {"approval_handled": msg.error_approval_handled, "tier2_commit": msg.error_tier2_commit,
                       "answers_missing": msg.error_answers_missing, "question_needs_answers": msg.error_question_needs_answers}
            return {"ok": False, "error": err_map.get(err_code, msg.error_unsupported_approval.format(kind=draft.action_kind))}
        spoken_map = {"ask_user_answer": msg.spoken_answer, "tier1_allow": msg.spoken_allowed, "tier1_deny": msg.spoken_denied}
        return {"ok": True, "action_kind": draft.action_kind, "approval_id": item.approval_id, "sid": item.sid,
                "session_name": item.session_name, "spoken_result": spoken_map[binding.action_kind].format(session=item.session_name)}

    def release_all(self, reason: str) -> None:
        """Resolve every waiting approval with ``{}`` (terminal keeps its prompt) on shutdown."""
        for item in list(self.approvals.values()):
            if not item.resolved:
                item.resolved = True
                item.resolution = reason
                if not item.future.done():
                    item.future.set_result({})
