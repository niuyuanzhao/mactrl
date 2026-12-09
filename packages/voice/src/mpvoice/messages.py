"""Localized voice copilot copy: English defaults plus packaged locale catalogs.

Every spoken line, status detail, readback, model prompt, and tool description lives here so
the runtime code carries no user-facing literals. ``bundle_settings.voice.locale`` selects a
packaged catalog and ``bundle_settings.voice.messages`` overrides individual keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib import resources
from typing import Any

from pydantic import BaseModel, ConfigDict

LOCALES = ("en", "zh-Hans")

_SYSTEM = """You are the user's hands-free voice copilot, supervising several local Claude Code sessions through a read-only side channel.

Hard rules (never break them):
1. Short spoken answers: the user is driving or resting. Answer briefly and naturally, with no Markdown, no code blocks, and no small talk (usually one to three sentences; expand only when asked for details).
2. Zero-pollution read-only queries: when the user asks which sessions exist, who is waiting, what changed, or what an error says, call list_sessions or recap_session (never message the session).
3. Mandatory two-step readback:
   - To send an instruction to a session, answer an AskUserQuestion, or approve or deny a Tier 1 routine permission, you must first call stage_message / stage_answer / stage_tier1_approval.
   - Read the returned readback_text back clearly, including the target session and the full content, then stop and ask "Confirm?".
   - Only after hearing an explicit yes in the next turn (yes / go ahead / proceed / send it / confirm) may you call commit_action(draft_id); if the user says cancel / never mind / don't send / change it, call cancel_action immediately.
   - Never call stage_* and commit_action in the same turn.
4. Never approve high-risk permissions: Tier 2 requests are refused in code and left to the Mac terminal; just remind the user that they cannot be approved by voice and must be handled at the computer."""


class VoiceMessages(BaseModel):
    """One field per user-visible voice string, prompt, and tool description."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Status details.
    status_connected: str = "Connected; standing by (updates are announced automatically)"
    status_handshake: str = "Handshake complete ({client})"
    status_mode: str = "Mode: {mode} / channel: {backend}"
    status_listening_fallback: str = "Switched to the free fallback channel; go ahead…"
    status_listening_cooldown: str = "Realtime is cooling down; using fallback dictation…"
    status_listening_no_key: str = "Realtime is disabled (no CPA key); using fallback dictation…"
    status_listening: str = "Listening…"
    status_processing_voice: str = "Processing the voice command…"
    status_idle: str = "Standing by"
    status_thinking: str = "Thinking…"
    status_tts_degraded: str = "Speech synthesis degraded to captions"
    status_interrupted: str = "Interrupted"
    status_awaiting_followup: str = "Waiting for a follow-up"
    status_idle_sleep: str = "Idle; realtime closed to save quota (speak to wake it)"
    status_heard_speech: str = "Hearing you…"
    status_replying: str = "Replying…"
    status_reply_done: str = "Reply finished; ask a follow-up any time"
    status_rt_cooled: str = "Realtime cooled down; using the free fallback"
    status_rt_error: str = "Realtime channel error"
    status_fallback_transcribing: str = "Transcribing on the free channel…"
    status_stt_failed: str = "Transcription failed"
    status_stt_empty: str = "Could not hear that; please try again"
    status_frontdesk: str = "Front desk working…"
    # Client-visible errors.
    error_tts: str = "Speech synthesis failed (caption kept): {error}"
    error_rt_interrupted: str = "Realtime connection dropped; switching to the fallback: {error}"
    error_rt_mode_sync: str = "Realtime mode sync failed; disconnected, the next turn reconnects with the new mode: {error}"
    error_rt_connect: str = "Realtime connection failed; switching to the free fallback: {error}"
    error_rt_closed: str = "Realtime connection closed: {error}"
    error_rt_quota_text: str = "Realtime hit the upstream quota; cooling down and answering on the free fallback."
    error_rt_cooldown_text: str = "Realtime failed repeatedly; paused for {duration} and answering on the free fallback."
    error_rt_transient_text: str = "Realtime had a transient error; answering on the free fallback."
    error_rt_quota_audio: str = "Realtime hit the upstream quota; cooling down and transcribing on the free fallback."
    error_rt_cooldown_audio: str = "Realtime failed repeatedly; paused for {duration} and transcribing on the free fallback."
    error_rt_transient_audio: str = "Realtime had a transient error; transcribing on the free fallback."
    error_rt_upstream: str = "Realtime error: {error}"
    error_stt: str = "Transcription failed: {error}"
    error_cpa_key_missing: str = (
        "Realtime is not enabled: no CPA client key is configured or readable; this turn uses the free fallback."
    )
    error_speech_key_missing: str = (
        "No AIStudio2API key is configured; free speech synthesis and transcription are unavailable"
    )
    reply_frontdesk_unavailable: str = "The front desk model is unavailable: {error}"
    reply_too_many_steps: str = "That took too many steps; please ask again."
    reply_ok: str = "OK."
    spoken_draft_cancelled: str = "Cancelled the pending draft."
    spoken_action_failed: str = "Could not do that: {error}"
    tool_same_turn_commit: str = (
        "Do not commit in the same turn without the user's readback confirmation. Read readback_text to the "
        "user and wait for an explicit yes in the next turn."
    )
    tool_unknown: str = "Unknown tool: {name}"
    duration_minutes: str = "{n} min"
    duration_minutes_fraction: str = "{x:.1f} min"
    duration_seconds: str = "{n} s"
    stt_hotword_hint: str = "Common technical terms and session names: {words}"
    # Speech sanitizer replacements.
    secret_redacted: str = "[redacted credential]"
    code_elided: str = "(code omitted)"
    # Session labels and announcements.
    label_unknown_session: str = "unknown session"
    label_unknown_project: str = "unknown project"
    label_session: str = "session"
    headline_tier2: str = (
        "High-risk request: {session} wants to run {summary}. Voice cannot approve high-risk actions; "
        "confirm at the Mac terminal later."
    )
    headline_subagent_permission: str = "A subagent of {session} requested {tool}; it stays in the Mac terminal."
    headline_question: str = "{session} has a question: {question}. {options}"
    headline_question_options: str = "Options: {options}."
    option_separator: str = ", "
    headline_tier1: str = "{session} requests a routine permission: {summary}. Hear the details or stage a confirmation?"
    headline_stop_waiting_bg: str = "{session} is waiting for background tasks and will resume automatically."
    headline_stop_with_message: str = "{session} just finished this turn. {message}"
    headline_stop: str = "{session} finished this turn."
    headline_stop_failure: str = "{session} stopped with an error: {error}"
    default_stop_error: str = "run interrupted"
    headline_subagent_stop: str = "{session}'s {agent} finished. {message}"
    default_agent: str = "subagent"
    headline_push_fallback: str = "{session} has an update"
    push_attention_words: tuple[str, ...] = ("approv", "waiting")
    # Readbacks and staging errors.
    readback_message: str = "About to send to session {session}: {text}. {warning}Send it?"
    readback_bypass_warning: str = (
        "(Note: this session runs in bypass mode; without crossSessionInbound the message waits for "
        "confirmation in the terminal) "
    )
    readback_approval: str = "About to {verb} the routine permission of session {session}: {summary}. Confirm {verb}?"
    verb_allow: str = "approve"
    verb_deny: str = "deny"
    readback_answer: str = "About to answer the question of session {session}: {pairs}. Submit?"
    answer_pair: str = "{question} -> {answer}"
    answer_pair_separator: str = "; "
    error_empty_message: str = "The message is empty"
    error_message_too_long: str = "The voice message is too long (limit 4000 characters)"
    error_session_not_found: str = "No online session matches: {query}"
    error_no_inbox: str = "Session {session} has no messaging inbox; it cannot be delivered safely"
    error_no_pane: str = "Session {session} has no tmux pane on the configured socket; it cannot be delivered"
    error_session_blocked: str = (
        "Session {session} is blocked on a prompt ({pending}); a plain message would only queue and would not "
        "answer it. Handle the prompt or use the approval or answer tools first."
    )
    default_pending: str = "pending approval"
    error_inbox_verify: str = "Verifying the session inbox failed: {error}"
    error_decision: str = "decision must be allow or deny"
    error_approval_gone: str = "The permission request no longer exists, was handled in the terminal, or timed out"
    error_tier2_stage: str = (
        "High-risk (Tier 2) permission requests cannot be approved or denied by voice or phone; handle them at the "
        "Mac terminal"
    )
    error_question_allow: str = "AskUserQuestion cannot be allowed bare; use stage_answer with explicit answers"
    error_question_gone: str = "The question no longer exists, was answered in the terminal, or timed out"
    error_not_question: str = "The target approval is not an AskUserQuestion"
    error_answers_shape: str = "answers must be a non-empty mapping (question text -> option label)"
    error_questions_missing: str = "The original request has no questions structure"
    error_answers_unmatched: str = "answers did not match any original question"
    detail_no_draft: str = "There is no pending draft"
    error_draft_mismatch: str = "draft_id does not match"
    error_missing_draft_id: str = "Missing draft_id; stage and read back first"
    error_draft_replayed: str = "This draft was already submitted; refusing to send it again"
    error_draft_missing: str = "The pending draft is missing, replaced, or expired; please give the instruction again"
    error_draft_state: str = "The draft cannot be submitted in state {status}"
    error_draft_expired: str = "The readback draft expired; please say it again"
    error_delivery: str = "Delivery failed: {error}"
    error_unknown_action: str = "Unknown action kind: {kind}"
    error_session_offline: str = "Session {session} went offline"
    error_session_blocked_now: str = "The pre-send check found {session} blocked on a prompt; delivery aborted"
    error_session_restarted: str = "Session {session} restarted; please confirm again"
    error_approval_handled: str = "The permission or question was already handled in the terminal or expired"
    error_tier2_commit: str = "High-risk (Tier 2) permissions cannot be approved or denied remotely"
    error_answers_missing: str = "AskUserQuestion is missing a valid updatedInput.answers"
    error_question_needs_answers: str = "AskUserQuestion requires answers"
    error_unsupported_approval: str = "Unsupported approval action: {kind}"
    spoken_sent: str = "Sent to {session}."
    spoken_answer: str = "Submitted your answer to {session}."
    spoken_allowed: str = "Approved {session}'s routine permission."
    spoken_denied: str = "Denied {session}'s request."
    default_deny_message: str = "The user denied this request through the voice copilot"
    # Permission summaries.
    summary_command: str = "Command: {command}"
    summary_readonly_command: str = "Read-only command: {command}"
    summary_tool: str = "Call {tool}"
    summary_read: str = "{tool} {name}"
    summary_edit: str = "Edit {name}"
    summary_question_default: str = "asked you a question"
    # Recap and headline prompts.
    recap_not_found: str = "No online session found: {query}"
    recap_plain: str = "Session {session} is {state}. {latest}"
    recap_latest: str = "Latest: {text}"
    recap_header: str = "Session: {session} (project {project}, state {state})"
    recap_pending_tool: str = "Open tool call: {tool}"
    recap_pending_approval: str = "Pending approval (Tier {tier}): {summary} ({reason})"
    recap_git: str = "Git change summary:\n{stat}"
    recap_turns: str = "Recent conversation and tool output:"
    recap_pane: str = "Terminal screen tail (read-only):\n{pane}"
    recap_ask_detail: str = "Recap the recent changes, key errors, and the current blocker in detail"
    recap_ask_brief: str = "Summarize the latest progress and what needs my decision in two or three spoken sentences"
    recap_prompt: str = (
        "You are a zero-pollution, read-only copilot for a driver. Answer only from the facts below and never "
        "invent anything.\nReply in plain spoken language ready to read aloud (at most 120 words, no Markdown or "
        "code blocks; keep code and command names verbatim).\nUser question: {question}\n\n{facts}"
    )
    recap_fallback: str = "Session {session} is {state}. {detail}"
    recap_model_unavailable: str = "(summary model unavailable: {error})"
    turn_tool_call: str = "[call {tool}: {brief}]"
    turn_tool_error: str = "[tool error: {text}]"
    turn_tool_output: str = "[tool output: {text}]"
    headline_prompt: str = (
        "Compress this Claude Code session update into one short spoken sentence (at most 25 words) suitable "
        "while driving.\nState the result, where it is stuck, or the key error; no greetings, no Markdown, and "
        "never say that no action is needed.\n\n{context}"
    )
    headline_dismissive: tuple[str, ...] = ("no action needed", "nothing to do", "no action required")
    # Front desk model prompt and tool schema descriptions.
    system_instructions: str = _SYSTEM
    tool_list_sessions: str = (
        "Read-only list of every online local Claude Code session with its state (idle/busy/blocked/"
        "waiting_approval) and pending Tier 1 approvals or questions."
    )
    tool_recap_session: str = (
        "Zero-pollution read-only recap of a session's recent conversation, raw errors, git diff, and terminal "
        "tail; never writes into the session context."
    )
    tool_recap_session_arg: str = "Session name, project name, or sid prefix; empty means the focused session"
    tool_recap_question_arg: str = "The specific detail the user asked about (optional)"
    tool_recap_depth_arg: str = "brief = two or three sentences; detail = full error, git diff, and terminal tail"
    tool_stage_message: str = (
        "[Step 1: stage and read back] Freeze a message for a session and produce the readback. Nothing is sent: "
        "read it back and wait for an explicit yes before calling commit_action."
    )
    tool_stage_message_session_arg: str = "Target session name, project name, or sid"
    tool_stage_message_text_arg: str = "The complete message for that session"
    tool_stage_tier1: str = (
        "[Step 1: stage and read back] Stage a Tier 1 routine permission decision (Tier 2 is refused by the "
        "system). Read it back and wait for a yes before calling commit_action."
    )
    tool_stage_tier1_approval_arg: str = "Pending approval ID (ap_...)"
    tool_stage_tier1_deny_arg: str = "Reason for denial (optional, deny only)"
    tool_stage_answer: str = (
        "[Step 1: stage and read back] Stage the answer the user chose for an AskUserQuestion. Read the chosen "
        "answer back and wait for confirmation before calling commit_action."
    )
    tool_stage_answer_approval_arg: str = "Approval ID of the question (ap_...)"
    tool_stage_answer_answers_arg: str = "Mapping from question text (or index '0'/'1') to the option label"
    tool_commit: str = (
        "[Step 2: confirm] Call only after the user heard the readback and explicitly agreed; delivers the frozen "
        "draft_id."
    )
    tool_commit_draft_arg: str = "The draft_id returned by stage_*"
    tool_cancel: str = "Cancel the pending readback draft."
    tool_cancel_draft_arg: str = "Optional draft_id"


def load_voice_messages(locale: str, overrides: Mapping[str, Any] | None = None) -> VoiceMessages:
    """Return the packaged catalog for ``locale`` with optional per-key overrides applied."""
    if locale not in LOCALES:
        raise ValueError(f"Unsupported voice locale {locale!r}; expected one of {', '.join(LOCALES)}.")
    data: dict[str, Any] = {}
    if locale != "en":
        catalog = resources.files("mpvoice").joinpath("locales", f"{locale}.json")
        data = VoiceMessages.model_validate_json(catalog.read_bytes()).model_dump(exclude_unset=True)
    return VoiceMessages.model_validate({**data, **dict(overrides or {})})


def format_duration(seconds: float, messages: VoiceMessages) -> str:
    """Render a cooldown: whole minutes, fractional minutes, or seconds under one minute."""
    secs = int(round(max(0.0, float(seconds))))
    if secs >= 60:
        if secs % 60 == 0:
            return messages.duration_minutes.format(n=secs // 60)
        return messages.duration_minutes_fraction.format(x=secs / 60)
    return messages.duration_seconds.format(n=secs)
