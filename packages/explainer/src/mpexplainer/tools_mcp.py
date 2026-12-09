"""ExplainTools: the stdio MCP server the native explainer CLI child uses for read-only tools.

Nine tools: workspace PDF pages, linked source transcripts, the explain stream's own
history, Lean snippet verification, knowledge search/list/read, and two proposal tools
that only append to a per-stream event queue. The host drains that queue after a turn
succeeds and discards it after a failure, so drafts never bypass user approval.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import uuid

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from mpexplainer.lean_snippet import LeanSnippetVerifier
from mpexplainer.runtime import _validate_workspace_read_path
from mpexplainer.settings import LeanSettings

SERVER_NAME = "ExplainTools"
MAX_PDF_PAGES_PER_CALL = 12
MAX_PDF_TOTAL_CHARS = 36000
MAX_PDF_PAGE_CHARS = 12000
_EID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NOTE_REL_RE = re.compile(r"^[^/\\\x00][^\x00]*\.md$", re.I)
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_PROPOSAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def mcp_events_file(cache_dir: Path | str, eid: str) -> Path:
    """Return the proposal queue file of one explain stream."""
    if not _EID_RE.fullmatch(eid):
        raise ValueError("Invalid explain stream id.")
    return Path(cache_dir) / "explain-runtime" / f"mcp-events.{eid}.jsonl"


class ExplainToolsConfig(BaseModel):
    """Configuration file written (mode 0600) by the explainer runtime for the tools server child."""

    model_config = ConfigDict(extra="forbid")

    workspace_root: Path
    cache_dir: Path
    eid: str = "main"
    state_file: Path | None = None
    sessions_root: Path | None = None
    claude_config_dir: Path | None = None
    excluded_cwds: list[Path] = Field(default_factory=list)
    transcript_asset_root: Path | None = None
    knowledge: dict[str, Any] | None = None
    state_dir: Path | None = None
    lean: LeanSettings = Field(default_factory=LeanSettings)


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def _format_turn(turn: dict[str, Any]) -> dict[str, Any]:
    texts: list[str] = []
    tools: list[str] = []
    for block in turn.get("blocks") or []:
        kind = block.get("type")
        if kind in ("text", "thinking") and block.get("text"):
            texts.append(str(block["text"]))
        elif kind == "tool_use":
            tools.append(f"{block.get('name')}({json.dumps(block.get('input'), ensure_ascii=False)[:400]})")
        elif kind == "tool_result" and block.get("text"):
            texts.append("[tool result] " + str(block["text"])[:2000])
    return {
        "idx": turn.get("idx"),
        "uuid": turn.get("uuid"),
        "role": turn.get("role"),
        "ts": turn.get("ts"),
        "text": "\n".join(texts)[:12000],
        "tools": tools,
    }


class ExplainTools:
    """Implementation of the ExplainTools tool set (directly callable in tests)."""

    def __init__(self, config: ExplainToolsConfig, *, knowledge: Any | None = None, view: Any | None = None,
                 lean: LeanSnippetVerifier | None = None) -> None:
        self._config = config
        self._workspace_root = Path(os.path.realpath(config.workspace_root))
        self._events_file = mcp_events_file(config.cache_dir, config.eid)
        self._knowledge = knowledge
        self._view = view
        self._lean = lean

    @classmethod
    def from_config(cls, config: ExplainToolsConfig) -> ExplainTools:
        """Build the tool set with transcript view, knowledge services and Lean verifier from config."""
        view = None
        if config.sessions_root is not None or config.claude_config_dir is not None:
            from mptranscripts.sessions import SessionLocator
            from mptranscripts.view import TranscriptView

            sessions_root = config.sessions_root or Path(config.claude_config_dir or ".") / "projects"
            locator = SessionLocator(
                sessions_root, config.claude_config_dir,
                excluded_cwds=frozenset(str(p) for p in config.excluded_cwds),
            )
            assets = config.transcript_asset_root or config.cache_dir / "transcript-assets"
            view = TranscriptView(locator, assets)
        knowledge = None
        if config.knowledge is not None and config.state_dir is not None:
            from mpknowledge.services import KnowledgeServices
            from mpknowledge.settings import KnowledgeSettings

            knowledge = KnowledgeServices.build(
                KnowledgeSettings.model_validate(config.knowledge),
                state_dir=config.state_dir,
                cache_dir=config.cache_dir,
            )
        sandbox = config.lean.sandbox_dir or config.cache_dir / "lean-sandbox"
        lean = LeanSnippetVerifier(sandbox, executable=config.lean.executable, project_roots=config.lean.project_roots)
        return cls(config, knowledge=knowledge, view=view, lean=lean)

    def close(self) -> None:
        """Release knowledge resources owned by the tool set."""
        if self._knowledge is not None:
            self._knowledge.close()

    def _append_event(self, event: dict[str, Any]) -> None:
        self._events_file.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(self._events_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def ws_read_pdf(self, rel_path: str, start_page: int = 1, end_page: int = 5) -> dict[str, Any]:
        """Read text from a page range of a workspace PDF (at most 12 pages and 36000 characters)."""
        ok, reason = _validate_workspace_read_path(self._workspace_root, str(rel_path or ""))
        if not ok:
            return _error(reason)
        raw = str(rel_path).strip()
        full = Path(os.path.realpath(raw if os.path.isabs(raw) else self._workspace_root / raw))
        rel = full.relative_to(self._workspace_root).as_posix()
        if not full.is_file():
            return _error(f"File not found: {rel}")
        if not rel.lower().endswith(".pdf"):
            return _error(f"Only PDF files are supported: {rel}")
        first = max(1, int(start_page or 1))
        last = max(first, min(int(end_page or first + 4), first + MAX_PDF_PAGES_PER_CALL - 1))
        try:
            import pymupdf
        except ImportError as exc:
            return _error(f"PyMuPDF is unavailable: {exc}")
        try:
            with pymupdf.open(str(full)) as doc:
                total = len(doc)
                if total == 0:
                    return {"ok": True, "rel_path": rel, "total_pages": 0, "start_page": first, "end_page": 0, "pages": []}
                if first > total:
                    return {"ok": False, "error": f"start_page {first} exceeds {total} pages", "total_pages": total}
                pages: list[dict[str, Any]] = []
                used = 0
                truncated = False
                for number in range(first, min(last, total) + 1):
                    remaining = MAX_PDF_TOTAL_CHARS - used
                    if remaining <= 0:
                        truncated = True
                        break
                    text = doc[number - 1].get_text("text") or ""
                    cap = min(MAX_PDF_PAGE_CHARS, remaining)
                    if len(text) > cap:
                        text, truncated = text[:cap], True
                    used += len(text)
                    pages.append({"page": number, "text": text})
        except (RuntimeError, ValueError, OSError) as exc:
            return _error(f"PDF read failed: {exc}")
        out: dict[str, Any] = {
            "ok": True, "rel_path": rel, "total_pages": total, "start_page": first,
            "end_page": pages[-1]["page"] if pages else first, "pages": pages,
        }
        if truncated:
            out["truncated"] = True
        return out

    def read_source_transcript(self, sid: str, agent_id: str = "", turn_uuid: str = "",
                               offset: int | None = None, limit: int = 20, query: str = "") -> dict[str, Any]:
        """Page or search a linked source session (the host hook enforces which sids are allowed)."""
        sid_s = str(sid or "").strip()
        if not sid_s:
            return _error("sid is required")
        if self._view is None:
            return _error("Transcript discovery is not configured.")
        page = self._view.get_turns(
            sid_s, agent_id=str(agent_id or "").strip() or None,
            offset=max(0, int(offset)) if offset is not None else None,
            limit=max(1, min(int(limit or 20), 100)),
            around_uuid=str(turn_uuid or "").strip() or None,
            query=str(query or "").strip() or None, include_subagents=False,
        )
        if not page:
            return _error(f"Session not found: {sid_s}")
        return {
            "ok": True, "sid": sid_s, "agent_id": str(agent_id or ""),
            "total": page["total"], "offset": page["offset"],
            "has_more_before": page["has_more_before"], "has_more_after": page["has_more_after"],
            "subagents": self._view.list_subagents(sid_s, limit=12),
            "turns": [_format_turn(t) for t in page["turns"]],
        }

    def _history_events(self) -> list[dict[str, Any]]:
        path = self._config.state_file
        if path is None:
            return []
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise ValueError(f"Explain history is unreadable: {type(exc).__name__}") from None
        eid = self._config.eid
        excluded = set((raw.get("excluded_turns") or {}).get(eid) or ())
        deleted = set((raw.get("deleted_turns") or {}).get(eid) or ())
        events = [ev for ev in (raw.get("sessions") or {}).get(eid) or [] if isinstance(ev, dict)]
        return [
            ev for ev in events
            if str(ev.get("turn_id") or "") not in excluded and str(ev.get("turn_id") or "") not in deleted
        ]

    def read_explain_history(self, offset: int | None = None, limit: int = 20, query: str = "",
                             around_event_id: str = "") -> dict[str, Any]:
        """Page or search this stream's persisted history; turns excluded from context are never returned."""
        events = self._history_events()
        lim = max(1, min(int(limit or 20), 100))
        total = len(events)
        hits: list[str] | None = None
        if query and str(query).strip():
            needle = str(query).strip().lower()
            matched = [ev for ev in events if needle in f"{ev.get('question', '')} {ev.get('answer', '')}".lower()]
            hits = [str(ev.get("event_id") or ev.get("turn_id") or "") for ev in matched]
            page, start = matched[-lim:], 0
        else:
            if around_event_id:
                index = next((i for i, ev in enumerate(events) if ev.get("event_id") == around_event_id), None)
                start = max(0, index - lim // 2) if index is not None else max(0, total - lim)
            elif offset is None:
                start = max(0, total - lim)
            else:
                start = max(0, min(int(offset), total))
            page = events[start : start + lim]
        out: dict[str, Any] = {
            "ok": True, "eid": self._config.eid, "total": total, "offset": start,
            "has_more_before": hits is None and start > 0,
            "has_more_after": hits is None and start + len(page) < total,
            "events": [
                {
                    "event_id": ev.get("event_id") or ev.get("turn_id"),
                    "question": str(ev.get("question") or "")[:4000],
                    "answer": str(ev.get("answer") or "")[:12000],
                    "status": ev.get("status"),
                }
                for ev in page
            ],
        }
        if hits is not None:
            out["hits"] = hits
        return out

    def lean_verify(self, code: str, goal: str = "") -> dict[str, Any]:
        """Compile a Lean 4 snippet with the local toolchain; verified only on a complete clean result."""
        if self._lean is None:
            return _error("Lean verification is not configured.")
        result = self._lean.verify(str(code or ""))
        result["goal"] = str(goal or "").strip()
        return result

    def kb_search(self, query: str, top_k: int = 8) -> dict[str, Any]:
        """Hybrid RAG search over vault notes and memories plus a compact learner profile."""
        if self._knowledge is None:
            return _error("Knowledge base is not configured.")
        q = str(query or "").strip()
        result = self._knowledge.rag_search(q, top_k=max(1, min(int(top_k or 8), 20)))
        out: dict[str, Any] = {
            "ok": True,
            "query": q,
            "hits": [
                {
                    "doc_type": h.get("doc_type"), "title": h.get("title"), "source_id": h.get("source_id"),
                    "category": h.get("category"), "score": h.get("score"), "text": str(h.get("text") or "")[:1200],
                }
                for h in result.get("hits") or []
            ],
            "profile_summary": result.get("profile") if isinstance(result.get("profile"), dict) else None,
        }
        if result.get("profile_error"):
            out["profile_error"] = str(result["profile_error"])
        return out

    def kb_list_notes(self, category: str = "", query: str = "") -> dict[str, Any]:
        """List archived vault notes with their metadata."""
        if self._knowledge is None:
            return _error("Knowledge base is not configured.")
        notes = self._knowledge.list_notes(category=str(category or ""), query=str(query or ""))
        return {"ok": True, "count": len(notes), "notes": notes[:200]}

    def kb_read_note(self, target: str, include_related: bool = True) -> dict[str, Any]:
        """Read one vault note with frontmatter, links and related suggestions."""
        if self._knowledge is None:
            return _error("Knowledge base is not configured.")
        target_s = str(target or "").strip()
        if not target_s:
            return _error("target is required")
        note = self._knowledge.get_note(target_s, include_related=bool(include_related))
        if not note:
            return _error(f"Note not found: {target_s}")
        return {"ok": True, **{k: v for k, v in note.items() if k != "content"},
                "content": str(note.get("content") or "")[:24000]}

    def propose_note_draft(self, title: str, rel_path: str, content_md: str, tags: list[str] | None = None,
                           summary: str = "") -> dict[str, Any]:
        """Queue a versioned note draft for user approval; the vault is never written here."""
        rel = str(rel_path or "").strip().lstrip("/").replace("\\", "/")
        if not rel:
            return _error("rel_path is required")
        if not rel.lower().endswith(".md"):
            rel += ".md"
        if not _NOTE_REL_RE.fullmatch(rel) or ".." in rel.split("/"):
            return _error(f"Invalid note path: {rel_path}")
        content = str(content_md or "").strip()
        if not content:
            return _error("content_md is required")
        title_s = str(title or "").strip() or Path(rel).stem
        tag_list = [str(t).strip() for t in tags or [] if str(t or "").strip()] if isinstance(tags, list) else []
        cross_links: list[dict[str, Any]] = []
        if self._knowledge is not None:
            cross_links = self._knowledge.suggest_cross_links(f"{title_s}\n{content}"[:2000], exclude_rel=rel, limit=8)
        draft = {
            "eid": self._config.eid, "rel_path": rel, "title": title_s, "content": content, "tags": tag_list,
            "summary": str(summary or "").strip(), "cross_links": cross_links,
        }
        self._append_event({
            "id": str(uuid.uuid4()), "ts": time.time(), "kind": "note_draft", "eid": self._config.eid,
            "draft": draft, "summary": draft["summary"],
        })
        return {
            "ok": True, "status": "draft_queued_for_approval", "eid": self._config.eid, "rel_path": rel,
            "title": title_s, "summary": draft["summary"],
            "cross_links": [x.get("wikilink") for x in cross_links if isinstance(x, dict) and x.get("wikilink")],
            "vault_written": False,
        }

    def propose_remediation_draft(self, target_sid: str, summary: str, command: str,
                                  evidence: str = "") -> dict[str, Any]:
        """Queue a remediation instruction draft for user confirmation; nothing is sent to any session."""
        sid = str(target_sid or "").strip()
        summary_s = str(summary or "").strip()
        command_s = str(command or "").strip()
        for value, name in ((sid, "target_sid"), (summary_s, "summary"), (command_s, "command")):
            if not value:
                return _error(f"{name} is required")
        draft_id = str(uuid.uuid4())
        event: dict[str, Any] = {
            "id": draft_id, "ts": time.time(), "kind": "remediation_draft", "eid": self._config.eid,
            "target_sid": sid, "summary": summary_s, "command": command_s,
            "evidence": str(evidence or "").strip(), "status": "pending",
        }
        live = self._view.locator.resolve_live_session(sid) if self._view is not None else None
        if isinstance(live, dict) and type(live.get("pid")) is int and isinstance(live.get("procStart"), str):
            event["expected_pid"] = live["pid"]
            event["expected_proc_start"] = live["procStart"]
        self._append_event(event)
        return {
            "ok": True, "status": "remediation_draft_queued_for_approval", "draft_id": draft_id,
            "eid": self._config.eid, "target_sid": sid, "summary": summary_s, "command": command_s,
            "evidence": event["evidence"], "peer_message_sent": False,
        }


def create_explain_tools_server(tools: ExplainTools) -> MCPServer:
    """Register the nine ExplainTools tools on an MCP SDK server."""
    server = MCPServer(name=SERVER_NAME, instructions="Read-only explainer tools; proposals need user approval.")
    read_only = (
        ("ws_read_pdf", tools.ws_read_pdf),
        ("read_source_transcript", tools.read_source_transcript),
        ("read_explain_history", tools.read_explain_history),
        ("lean_verify", tools.lean_verify),
        ("kb_search", tools.kb_search),
        ("kb_list_notes", tools.kb_list_notes),
        ("kb_read_note", tools.kb_read_note),
    )
    for name, fn in read_only:
        server.add_tool(fn, name=name, description=(fn.__doc__ or "").strip(), annotations=_READ_ONLY)
    for name, fn in (("propose_note_draft", tools.propose_note_draft),
                     ("propose_remediation_draft", tools.propose_remediation_draft)):
        server.add_tool(fn, name=name, description=(fn.__doc__ or "").strip(), annotations=_PROPOSAL)
    return server


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ExplainTools server over stdio from a runtime-written configuration file."""
    parser = argparse.ArgumentParser(prog="mpexplainer.tools_mcp")
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    config = ExplainToolsConfig.model_validate_json(args.config.read_text(encoding="utf-8"))
    tools = ExplainTools.from_config(config)
    try:
        create_explain_tools_server(tools).run("stdio")
    finally:
        tools.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
