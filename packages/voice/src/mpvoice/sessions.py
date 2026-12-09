"""Read-only Claude session inspection, zero-pollution recaps, and verified message delivery.

Inspection reads ``<claude_dir>/sessions/*.json``, ``<claude_dir>/jobs/*/state.json``,
transcript JSONL tails, ``git diff --stat``, and ``tmux capture-pane`` without writing to
any session. Delivery either authenticates to the session's registered Unix-domain inbox
(verifying peer PID, UID, socket inode, and process start time) or pastes into the pane on
the configured tmux socket with bracketed paste followed by Enter.
"""

from __future__ import annotations

import collections
from collections.abc import Callable, Mapping
import glob
import json
import os
from pathlib import Path
from typing import Any, Literal
import uuid

from mpcore.process import run_argv
from mpcore.tmux import TmuxClient, TmuxTarget
from mptranscripts.inbox import InboxError, deliver_inbox_message
from mptranscripts.sessions import SessionLocator
from mpvoice.messages import VoiceMessages

_PENDING_TOOL_TAIL = 131_072
_RECENT_TURNS_TAIL = 262_144
_STATE_ORDER = {"waiting_approval": 0, "blocked": 1, "busy": 2, "idle": 3}

SummaryCaller = Callable[[str, str, int, float], str]
SanitizeFn = Callable[..., str]


# One exception type for every refused or unconfirmed delivery (inbox or tmux pane).
DeliveryError = InboxError


def deliver_to_tmux_pane(tmux_socket: str, pane_id: str, text: str, *, tmux_bin: str = "tmux") -> dict[str, Any]:
    """Paste ``text`` literally into ``pane_id`` on ``tmux_socket`` (bracketed paste) and press Enter."""
    pane = pane_id.strip()
    if not pane:
        raise DeliveryError("tmux_pane_missing")
    if "\x00" in text:
        raise DeliveryError("tmux_message_contains_nul")
    buf_name = f"mpvoice-{uuid.uuid4().hex[:10]}"
    load = run_argv(
        [tmux_bin, "-L", tmux_socket, "load-buffer", "-b", buf_name, "-"],
        input_bytes=text.encode("utf-8"),
        timeout=3.0,
    )
    if load.timed_out or load.returncode != 0:
        raise DeliveryError(f"tmux_load_buffer_failed:{load.stderr.decode('utf-8', 'replace').strip()[:120]}")
    paste = run_argv(
        [tmux_bin, "-L", tmux_socket, "paste-buffer", "-d", "-p", "-b", buf_name, "-t", pane],
        timeout=3.0,
    )
    if paste.timed_out or paste.returncode != 0:
        run_argv([tmux_bin, "-L", tmux_socket, "delete-buffer", "-b", buf_name], timeout=2.0)
        raise DeliveryError(f"tmux_paste_failed:{paste.stderr.decode('utf-8', 'replace').strip()[:120]}")
    enter = TmuxClient(TmuxTarget(socket=tmux_socket, pane=pane), tmux_bin=tmux_bin).send_keys("Enter")
    if enter.timed_out or enter.returncode != 0:
        raise DeliveryError(f"tmux_enter_failed:{enter.stderr.decode('utf-8', 'replace').strip()[:120]}")
    return {"transport": "tmux", "socket": tmux_socket, "pane_id": pane}


def parse_tmux_pane_ref(target_ref: str) -> str | None:
    """Extract a tmux pane ID from ``pane:%1`` or bare ``%1`` targets; None otherwise."""
    ref = target_ref.strip()
    if ref.startswith("pane:"):
        pane = ref[len("pane:"):].strip()
        return pane or None
    if ref.startswith("%") and ref[1:].isdigit():
        return ref
    return None


def _pane_lines(tmux_socket: str, tmux_bin: str) -> list[str]:
    result = run_argv(
        [
            tmux_bin, "-L", tmux_socket, "list-panes", "-a", "-F",
            "#{pane_id}\t#{window_id}\t#{window_name}\t#{@sid}\t#{@proj}\t#{pane_current_path}",
        ],
        timeout=2.0,
    )
    if result.timed_out or result.returncode != 0:
        return []
    return result.stdout.decode("utf-8", errors="replace").splitlines()


def _tail_pending_tool(transcript_path: str) -> str | None:
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    try:
        with open(transcript_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - _PENDING_TOOL_TAIL))
            raw = handle.read()
    except OSError:
        return None
    answered: set[str] = set()
    for line in reversed(raw.splitlines()):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = msg.get("content")
        if kind == "user":
            if isinstance(content, list):
                ids = [b["tool_use_id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id")]
                answered.update(ids)
                if ids:
                    continue
            origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
            if entry.get("isMeta") or origin.get("kind") == "task-notification":
                continue
            return None
        if kind != "assistant" or entry.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
            continue
        if not isinstance(content, list):
            return None
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") not in answered:
                return str(block.get("name") or "tool")
        return None
    return None


def _turn_parts(content: Any, messages: VoiceMessages) -> list[str]:
    if isinstance(content, str):
        return [content.strip()] if content.strip() else []
    if not isinstance(content, list):
        return []
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and block.get("text"):
            parts.append(str(block["text"]).strip())
        elif btype == "tool_use":
            tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
            brief = tool_input.get("command") or tool_input.get("file_path") or tool_input.get("pattern") or ""
            parts.append(messages.turn_tool_call.format(tool=str(block.get("name") or ""), brief=str(brief)[:120]))
        elif btype == "tool_result":
            raw_content = block.get("content")
            if isinstance(raw_content, list):
                text = " ".join(str(item.get("text") or "") for item in raw_content if isinstance(item, dict))
            else:
                text = str(raw_content or "")
            if block.get("is_error") or text.strip():
                template = messages.turn_tool_error if block.get("is_error") else messages.turn_tool_output
                parts.append(template.format(text=text.strip()[:400]))
    return parts


class SessionSnapshotter:
    """Zero-pollution read-only view of online Claude Code sessions, transcripts, git status, and tmux panes."""

    def __init__(
        self,
        *,
        claude_dir: Path | str | None,
        workspace_root: Path | str,
        tmux_socket: str = "claude",
        tmux_bin: str = "tmux",
        messages: VoiceMessages | None = None,
        call_summary: SummaryCaller | None = None,
        fast_model: str = "im-model",
        recap_model: str = "general-fast",
        sanitize: SanitizeFn | None = None,
    ) -> None:
        self._claude_dir = Path(os.path.expanduser(str(claude_dir))) if claude_dir is not None else None
        self._locator = (
            SessionLocator(self._claude_dir / "projects", self._claude_dir) if self._claude_dir is not None else None
        )
        self._workspace_root = os.path.realpath(os.path.expanduser(str(workspace_root)))
        self._tmux_socket = tmux_socket
        self._tmux_bin = tmux_bin
        self._messages = messages or VoiceMessages()
        self._call_summary = call_summary
        self._fast_model = fast_model
        self._recap_model = recap_model
        self._sanitize = sanitize or (lambda text, **_kw: str(text or "").strip())

    @property
    def tmux_socket(self) -> str:
        """Return the tmux socket inspected for panes and captures."""
        return self._tmux_socket

    @property
    def claude_dir(self) -> Path | None:
        """Return the Claude config directory (sessions/, jobs/, projects/), or None when not configured."""
        return self._claude_dir

    def read_live_session_files(self) -> dict[str, dict[str, Any]]:
        """Return live roster registrations (``<claude_dir>/sessions/*.json`` with a live PID)."""
        return {} if self._locator is None else self._locator.live_sessions_map(force=True)

    def read_job_states(self) -> dict[str, dict[str, Any]]:
        """Read ``<claude_dir>/jobs/*/state.json`` indexed by sessionId."""
        out: dict[str, dict[str, Any]] = {}
        if self._claude_dir is None:
            return out
        for fp in glob.glob(str(self._claude_dir / "jobs" / "*" / "state.json")):
            try:
                state = json.loads(Path(fp).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(state, dict) and state.get("sessionId"):
                out[str(state["sessionId"])] = state
        return out

    def read_tmux_panes(self) -> dict[str, dict[str, str]]:
        """List panes on the configured tmux socket indexed by ``@sid``."""
        mapping: dict[str, dict[str, str]] = {}
        for line in _pane_lines(self._tmux_socket, self._tmux_bin):
            parts = line.split("\t")
            if len(parts) < 6:
                continue
            pane_id, win_id, win_name, sid, proj, cwd = parts[:6]
            if sid.strip():
                mapping[sid.strip()] = {
                    "pane_id": pane_id.strip(),
                    "window_id": win_id.strip(),
                    "window_name": win_name.strip(),
                    "proj": proj.strip(),
                    "cwd": cwd.strip(),
                }
        return mapping

    def find_transcript_path(self, sid: str) -> str | None:
        """Locate ``<claude_dir>/projects/*/<sid>.jsonl``, or None when absent."""
        found = self._locator.find_session_file(sid) if self._locator is not None and sid else None
        return str(found) if found is not None else None

    def list_sessions(self, *, pending_approvals: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return online sessions sorted by urgency (waiting_approval, blocked, busy, idle)."""
        live = self.read_live_session_files()
        if not live:
            return []
        jobs = self.read_job_states()
        panes = self.read_tmux_panes()
        by_sid: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        if pending_approvals:
            for item in pending_approvals.values():
                if not item.resolved:
                    by_sid[item.sid].append(item.to_public())
        rows: list[dict[str, Any]] = []
        for sid, rec in live.items():
            job = jobs.get(sid) or {}
            pane = panes.get(sid) or {}
            cwd = str(rec.get("cwd") or pane.get("cwd") or pane.get("proj") or "")
            name = str(rec.get("name") or pane.get("window_name") or (os.path.basename(cwd.rstrip("/")) if cwd else sid[:8]))
            status = str(rec.get("status") or "idle")
            tempo = str(job.get("tempo") or "")
            transcript = str(job.get("linkScanPath") or "") or (self.find_transcript_path(sid) or "")
            pending_tool = _tail_pending_tool(transcript) if (tempo == "blocked" or status == "busy") else None
            approvals = by_sid.get(sid) or []
            if approvals:
                eff = "waiting_approval"
            elif tempo == "blocked" and pending_tool:
                eff = "blocked"
            elif status == "busy" or tempo == "active":
                eff = "busy"
            else:
                eff = "idle"
            rows.append({
                "sid": sid,
                "name": name,
                "cwd": cwd,
                "project": os.path.basename(cwd.rstrip("/")) if cwd else name,
                "pid": rec.get("pid"),
                "kind": rec.get("kind") or "",
                "status": status,
                "tempo": tempo,
                "state": eff,
                "pending_tool": pending_tool or "",
                "pending_approvals": approvals,
                "has_inbox": bool(rec.get("messagingSocketPath")),
                "pane_id": pane.get("pane_id") or "",
                "window_name": pane.get("window_name") or "",
                "permission_mode": str(rec.get("permissionMode") or rec.get("permission_mode") or ""),
            })
        rows.sort(key=lambda r: (_STATE_ORDER.get(r["state"], 9), r["name"].lower()))
        return rows

    def resolve_session(self, query: str, *, pending_approvals: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Resolve an online session by exact sid/name, prefix, or substring; empty returns the most urgent."""
        needle = (query or "").strip().lower()
        sessions = self.list_sessions(pending_approvals=pending_approvals)
        if not sessions:
            return None
        if not needle:
            return sessions[0]
        for row in sessions:
            if row["sid"].lower() == needle or row["name"].lower() == needle:
                return row
        for row in sessions:
            if (
                row["sid"].lower().startswith(needle)
                or needle in row["name"].lower()
                or needle in row["project"].lower()
                or needle in row["window_name"].lower()
            ):
                return row
        return None

    def read_recent_turns(self, sid: str, *, limit: int = 8, max_chars: int = 8000) -> list[dict[str, str]]:
        """Read up to ``limit`` recent user/assistant turns from the last 256 KiB of the transcript."""
        fp = self.find_transcript_path(sid)
        if not fp or not os.path.isfile(fp):
            return []
        try:
            with open(fp, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - _RECENT_TURNS_TAIL))
                raw = handle.read()
        except OSError:
            return []
        items: list[dict[str, str]] = []
        total = 0
        for line in reversed(raw.splitlines()):
            if len(items) >= limit or total >= max_chars:
                break
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("isSidechain"):
                continue
            kind = entry.get("type")
            if kind not in ("user", "assistant"):
                continue
            msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            joined = " ".join(_turn_parts(msg.get("content"), self._messages)).strip()
            if not joined:
                continue
            if len(joined) > 1200:
                joined = joined[:1200] + "…"
            items.append({"role": kind, "text": joined})
            total += len(joined)
        items.reverse()
        return items

    def git_diff_stat(self, cwd: str) -> str:
        """Return read-only ``git diff --stat`` (or short status) for ``cwd``, bounded to 1500 chars."""
        if not cwd or not os.path.isdir(cwd):
            return ""
        status = run_argv(["git", "-C", cwd, "status", "-s", "--untracked-files=no"], timeout=2.5)
        if status.timed_out or status.returncode != 0:
            return ""
        short = status.stdout.decode("utf-8", errors="replace").strip()
        if not short:
            return ""
        diff = run_argv(["git", "-C", cwd, "diff", "--stat"], timeout=2.5)
        out = (diff.stdout.decode("utf-8", errors="replace") or short).strip()
        return out[:1500]

    def capture_pane(self, pane_id: str) -> str:
        """Read the last 25 non-empty lines of ``pane_id`` via ``tmux capture-pane``."""
        if not pane_id:
            return ""
        result = run_argv(
            [self._tmux_bin, "-L", self._tmux_socket, "capture-pane", "-p", "-S", "-60", "-t", pane_id],
            timeout=2.0,
        )
        if result.timed_out or result.returncode != 0:
            return ""
        lines = [line.rstrip() for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]
        return "\n".join(lines[-25:])[:1800]

    def summarize_headline(self, raw_context: str, fallback: str) -> str:
        """Compress an update via the fast model; return sanitized ``fallback`` on any failure."""
        clean = self._sanitize(raw_context, max_chars=900)
        if not clean or self._call_summary is None:
            return self._sanitize(fallback, max_chars=180)
        prompt = self._messages.headline_prompt.format(context=clean)
        try:
            out = self._sanitize(self._call_summary(prompt, self._fast_model, 200, 8.0), max_chars=160)
            if out and not any(bad.lower() in out.lower() for bad in self._messages.headline_dismissive):
                return out
        except Exception:
            pass
        return self._sanitize(fallback, max_chars=180)

    def build_recap(
        self,
        sid_or_name: str,
        *,
        question: str = "",
        depth: str = "brief",
        use_llm: bool = True,
        pending_approvals: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a read-only recap from transcript turns, git diff stat, and (for detail) pane capture."""
        msg = self._messages
        sess = self.resolve_session(sid_or_name, pending_approvals=pending_approvals)
        if sess is None:
            return {"ok": False, "error": msg.recap_not_found.format(query=sid_or_name)}
        sid = sess["sid"]
        turns = self.read_recent_turns(sid, limit=12 if depth == "detail" else 6, max_chars=12_000 if depth == "detail" else 5000)
        git_stat = self.git_diff_stat(sess.get("cwd") or "")
        pane_tail = self.capture_pane(sess.get("pane_id") or "") if depth == "detail" else ""
        facts = {
            "sid": sid,
            "name": sess["name"],
            "project": sess["project"],
            "state": sess["state"],
            "pending_tool": sess["pending_tool"],
            "pending_approvals": sess["pending_approvals"],
            "recent_turns": turns,
            "git_diff_stat": git_stat,
            "pane_tail": pane_tail,
        }
        last_text = turns[-1]["text"] if turns else ""
        if not use_llm or self._call_summary is None:
            latest = msg.recap_latest.format(text=last_text) if last_text else ""
            spoken = self._sanitize(msg.recap_plain.format(session=sess["name"], state=sess["state"], latest=latest), max_chars=360)
            return {"ok": True, "session": sess, "spoken_recap": spoken, "facts": facts}
        buf = [msg.recap_header.format(session=sess["name"], project=sess["project"], state=sess["state"])]
        if sess["pending_tool"]:
            buf.append(msg.recap_pending_tool.format(tool=sess["pending_tool"]))
        for ap in sess["pending_approvals"]:
            buf.append(msg.recap_pending_approval.format(tier=ap["tier"], summary=ap.get("summary") or ap.get("tool_name", ""), reason=ap["reason"]))
        if git_stat:
            buf.append(msg.recap_git.format(stat=git_stat))
        if turns:
            buf.append(msg.recap_turns)
            buf.extend(f"- [{turn['role']}] {turn['text']}" for turn in turns)
        if pane_tail:
            buf.append(msg.recap_pane.format(pane=pane_tail))
        ask = question.strip() or (msg.recap_ask_detail if depth == "detail" else msg.recap_ask_brief)
        prompt = msg.recap_prompt.format(question=ask, facts="\n".join(buf))
        try:
            spoken = self._sanitize(self._call_summary(prompt, self._recap_model, 1536, 18.0), max_chars=420)
        except Exception as exc:
            detail = last_text or msg.recap_model_unavailable.format(error=exc)
            spoken = self._sanitize(msg.recap_fallback.format(session=sess["name"], state=sess["state"], detail=detail), max_chars=360)
        return {"ok": True, "session": sess, "spoken_recap": spoken, "facts": facts}


def dispatch_session_message(
    snapshotter: SessionSnapshotter,
    target_ref: str,
    payload: Any,
    *,
    delivery_mode: Literal["auto", "inbox", "tmux"] = "auto",
    deliver_inbox: Callable[..., Any] = deliver_inbox_message,
    tmux_bin: str = "tmux",
) -> dict[str, Any]:
    """Deliver a staged message to a live session (inbox UDS or tmux pane), or fail clearly."""
    text = str(payload.get("text") if isinstance(payload, dict) else payload or "").strip()
    if not text:
        raise DeliveryError("empty_message")
    direct_pane = parse_tmux_pane_ref(target_ref)
    if direct_pane is not None:
        if delivery_mode == "inbox":
            raise DeliveryError("inbox_required_for_pane_target")
        return deliver_to_tmux_pane(snapshotter.tmux_socket, direct_pane, text, tmux_bin=tmux_bin)
    sess = snapshotter.resolve_session(target_ref)
    if sess is None:
        raise DeliveryError(f"session_not_found:{target_ref}")
    if sess["state"] in ("blocked", "waiting_approval"):
        raise DeliveryError(f"session_blocked:{sess['name']}")
    expected_pid = payload.get("expected_pid") if isinstance(payload, dict) else None
    if expected_pid is not None and sess.get("pid") != expected_pid:
        raise DeliveryError(f"session_restarted:{sess['name']}")
    if delivery_mode in ("auto", "inbox") and sess.get("has_inbox") and snapshotter.claude_dir is not None:
        msg_id = str(uuid.uuid4())
        row = {"pid": expected_pid or sess.get("pid"), "sessionId": sess["sid"]}
        expected_start = payload.get("expected_proc_start") if isinstance(payload, dict) else None
        deliver_inbox(snapshotter.claude_dir, row, text, msg_id, expected_start=expected_start)
        return {"transport": "inbox", "sid": sess["sid"], "session_name": sess["name"], "msg_id": msg_id}
    pane_id = str(sess.get("pane_id") or "").strip()
    if delivery_mode in ("auto", "tmux") and pane_id:
        res = deliver_to_tmux_pane(snapshotter.tmux_socket, pane_id, text, tmux_bin=tmux_bin)
        return {**res, "sid": sess["sid"], "session_name": sess["name"]}
    raise DeliveryError(f"no_delivery_channel:{sess['name']}")
