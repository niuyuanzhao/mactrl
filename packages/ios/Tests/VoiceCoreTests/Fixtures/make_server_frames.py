#!/usr/bin/env python3
"""Write server_frames.json: synthetic /ws/voice server-to-client frames for the iOS decoder tests.

The frames reproduce the wire shapes of the voice server (`state`, `event`, `status`, `transcript`,
`audio_start`, `audio_end`, `clear_audio`, `draft`, `action_result`, `approval_dismissed`, `ping`,
`pong`, `error`), including fields the client ignores, in the order a real session emits them.
All values are synthetic. Binary audio frames are recorded only by length.

Regenerate from any directory:
    python3 -I make_server_frames.py
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent / "server_frames.json"
SID_A = "11111111-aaaa-4bbb-8ccc-00000000000a"
SID_B = "22222222-aaaa-4bbb-8ccc-00000000000b"
T0 = 1_800_000_000.0
AUDIO_BYTES = 9600  # 200 ms of 24 kHz mono PCM16


def session(sid: str, name: str, state: str, status: str, approvals: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "sid": sid, "name": name, "cwd": f"/workspace/fixture/{name}", "project": name, "pid": 40001,
        "kind": "interactive", "status": status, "tempo": "active" if status == "busy" else "",
        "state": state, "pending_tool": "", "pending_approvals": approvals, "has_inbox": True,
        "pane_id": "%1" if name == "alpha" else "", "window_name": name, "permission_mode": "default",
    }


def approval(approval_id: str) -> dict[str, Any]:
    return {
        "approval_id": approval_id, "sid": SID_A, "session_name": "alpha", "project": "alpha",
        "tool_name": "Bash", "tier": 1, "kind": "readonly_bash", "reason": "read-only git query (status)",
        "summary": "Read-only command: git status", "questions": None, "created_at": T0 + 30,
        "expires_at": T0 + 90, "announced": True, "resolved": False,
    }


def state(focused: str, alpha_state: str = "busy", approvals: list[dict[str, Any]] | None = None,
          draft: dict[str, Any] | None = None) -> dict[str, Any]:
    pending = approvals or []
    return {"type": "state", "state": {
        "active_clients": 1, "focused_sid": focused,
        "sessions": [session(SID_A, "alpha", alpha_state, "busy", pending), session(SID_B, "beta", "idle", "idle", [])],
        "pending_approvals": pending, "active_draft": draft, "recent_events": [],
    }}


def status(value: str, mode: str, detail: str = "", backend: str = "fallback") -> dict[str, Any]:
    return {
        "type": "status", "state": value, "detail": detail, "mode": mode, "backend": backend,
        "realtime_active": False,
        "realtime_budget": {"hour_s": 0, "day_s": 0, "within_budget": True, "in_cooldown": False,
                            "cooldown_until": 0.0, "cooldown_remaining_s": 0.0, "cooldown_reason": ""},
        "caffeinate": False,
    }


def event(event_id: str, kind: str, tier: int, priority: int, headline: str, detail: str,
          approval_id: str = "", sid: str = SID_A, name: str = "alpha") -> dict[str, Any]:
    return {
        "event_id": event_id, "priority": priority, "kind": kind, "sid": sid, "session_name": name,
        "project": name, "headline": headline, "detail": detail, "approval_id": approval_id, "tier": tier,
        "created_at": T0 + 10, "meta": {"tool_name": "Bash", "summary": detail},
    }


def draft(draft_id: str, kind: str, readback: str, approval_id: str = "", sid: str = SID_A,
          name: str = "alpha") -> dict[str, Any]:
    return {
        "draft_id": draft_id, "action_kind": kind, "sid": sid, "session_name": name, "readback_text": readback,
        "approval_id": approval_id, "created_at": T0 + 40, "expires_at": T0 + 100, "ttl_remaining_s": 59.9,
        "status": "pending", "error": "",
    }


def speech(purpose: str, text: str, followup: float, source_event: dict[str, Any] | None = None) -> list[Any]:
    line: dict[str, Any] = {"type": "transcript", "role": "assistant", "text": text, "final": True, "purpose": purpose}
    if source_event is not None:
        line["event"] = source_event
    return [
        status("speaking", "handsfree"),
        line,
        {"type": "audio_start", "sample_rate": 24000, "channels": 1, "format": "pcm16le", "purpose": purpose},
        AUDIO_BYTES,
        {"type": "audio_end", "interrupted": False, "open_followup_s": followup},
        status("standby", "handsfree"),
    ]


def build() -> list[tuple[str, list[Any]]]:
    tier2 = event("ev000002", "permission_tier2", 2, 2,
                  "High-risk request: alpha wants to run git push --force origin main. "
                  "Voice cannot approve high-risk actions; confirm in the terminal.",
                  "High-risk or non-allowlisted Bash command; voice approval is disabled")
    bell = event("ev000003", "push_bell", 0, 4, "beta finished its task.", "", sid=SID_B, name="beta")
    tier1 = event("ev000004", "permission_tier1", 1, 2, "alpha asks to run git status. Approve?",
                  "Read-only command: git status", approval_id="ap_000001")
    tier1_late = event("ev000005", "permission_tier1", 1, 2, "alpha asks to run git log. Approve?",
                       "Read-only command: git log", approval_id="ap_000002")
    allow = draft("dr_000001", "tier1_allow", "Approve the routine permission for alpha: git status. Confirm?",
                  approval_id="ap_000001")
    message = draft("dr_000002", "message", "Send to beta: rerun the failing test. Confirm?", sid=SID_B, name="beta")
    message_again = draft("dr_000003", "message", "Send to beta: pull the latest main. Confirm?", sid=SID_B, name="beta")
    expiring = draft("dr_000004", "message", "Send to beta: stop the build. Confirm?", sid=SID_B, name="beta")
    return [
        ("connect", [status("standby", "standby", "Connected; standing by", backend="auto"), state("")]),
        ("client hello handsfree", [status("standby", "handsfree"), state("")]),
        ("client set_mode ptt", [status("standby", "ptt")]),
        ("client set_mode hands_free is ignored; mode stays ptt", [status("standby", "ptt")]),
        ("client set_mode handsfree", [status("standby", "handsfree")]),
        ("client ping -> pong", [{"type": "pong", "ts": T0 + 1.5}]),
        ("server keepalive ping", [{"type": "ping", "ts": T0 + 2.5}]),
        ("tier 2 permission request -> terminal-only event + announcement",
         [{"type": "event", "event": tier2}, *speech("announce", tier2["headline"], 10.0, tier2)]),
        ("push bell -> tier 0 event + announcement",
         [{"type": "event", "event": bell}, *speech("announce", bell["headline"], 8.0, bell)]),
        ("tier 1 permission request -> event with approval_id + announcement",
         [{"type": "event", "event": tier1}, *speech("announce", tier1["headline"], 10.0, tier1)]),
        ("client request_state: alpha waits for approval",
         [state(SID_A, "waiting_approval", [approval("ap_000001")])]),
        ("stage tier1 approval -> draft broadcast + per-client state",
         [{"type": "draft", "draft": allow}, state(SID_A, "waiting_approval", [approval("ap_000001")], allow)]),
        ("commit tier1 approval",
         [{"type": "approval_dismissed", "approval_ids": ["ap_000001"], "reason": "tier1_allow"},
          {"type": "draft", "draft": None, "reason": "sent"}, state(SID_A),
          {"type": "action_result", "result": {"ok": True, "action_kind": "tier1_allow", "approval_id": "ap_000001",
                                               "sid": SID_A, "session_name": "alpha",
                                               "spoken_result": "Approved the routine permission for alpha."}},
          *speech("action_result", "Approved the routine permission for alpha.", 0.0)]),
        ("stage message", [{"type": "draft", "draft": message}, state(SID_A, draft=message)]),
        ("commit message",
         [{"type": "draft", "draft": None, "reason": "sent"}, state(SID_A),
          {"type": "action_result", "result": {"ok": True, "action_kind": "message", "sid": SID_B,
                                               "session_name": "beta", "msg_id": "msg-000001",
                                               "spoken_result": "Sent to beta."}},
          *speech("action_result", "Sent to beta.", 0.0)]),
        ("stage message again", [{"type": "draft", "draft": message_again}, state(SID_A, draft=message_again)]),
        ("cancel draft",
         [{"type": "draft", "draft": None, "reason": "cancelled"}, state(SID_A),
          {"type": "action_result", "result": {"ok": True, "cancelled": True, "draft_id": "dr_000003"}},
          *speech("action_result", "Draft cancelled.", 0.0)]),
        ("cancel with no draft",
         [state(SID_A), {"type": "action_result", "result": {"ok": True, "cancelled": False,
                                                             "detail": "There is no draft to confirm"}}]),
        ("commit unknown draft",
         [state(SID_A),
          {"type": "action_result", "result": {"ok": False, "error": "The draft does not exist, was replaced or expired"}},
          *speech("action_result", "The draft does not exist, was replaced or expired.", 0.0)]),
        ("draft expiry", [{"type": "draft", "draft": expiring}, state(SID_A, draft=expiring),
                          {"type": "draft", "draft": None, "reason": "expired"}, state(SID_A)]),
        ("tier 1 request answered in terminal",
         [{"type": "event", "event": tier1_late}, *speech("announce", tier1_late["headline"], 10.0, tier1_late),
          {"type": "approval_dismissed", "approval_ids": ["ap_000002"], "reason": "answered_in_terminal"}]),
        ("client text -> user echo, thinking, spoken reply with follow-up",
         [{"type": "clear_audio"}, {"type": "transcript", "role": "user", "text": "Which sessions are active?", "final": True},
          status("thinking", "handsfree"),
          *speech("reply", "Two sessions — alpha is busy and beta is idle.", 10.0)]),
        ("realtime turn: speech start, user transcription, deltas, final line",
         [{"type": "clear_audio"}, status("listening", "handsfree"),
          {"type": "transcript", "role": "user", "text": "What is alpha doing?", "final": True},
          status("speaking", "handsfree"),
          {"type": "audio_start", "sample_rate": 24000, "channels": 1, "format": "pcm16le", "purpose": "reply"},
          AUDIO_BYTES,
          {"type": "transcript", "role": "assistant", "delta": "alpha is ", "final": False},
          {"type": "transcript", "role": "assistant", "delta": "running tests.", "final": False},
          {"type": "audio_end", "interrupted": False, "open_followup_s": 10.0},
          {"type": "transcript", "role": "assistant", "text": "alpha is running tests.", "final": True},
          status("standby", "handsfree")]),
        ("realtime upstream error", [{"type": "error", "message": "Realtime error: fixture upstream error"},
                                     status("standby", "handsfree")]),
        ("client mic_start and mic_stop without audio", [{"type": "clear_audio"}, status("listening", "handsfree"),
                                                         status("standby", "handsfree")]),
        ("client barge_in", [{"type": "clear_audio"}]),
    ]


def main() -> None:
    records: list[dict[str, Any]] = []
    for step, items in build():
        for item in items:
            records.append({"step": step, "binary_len": item} if isinstance(item, int) else {"step": step, "frame": item})
    document = {
        "_comment": "Synthetic /ws/voice server-to-client frames for the iOS decoder tests. "
                    "Regenerate with: python3 -I make_server_frames.py",
        "records": records,
    }
    OUT.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
