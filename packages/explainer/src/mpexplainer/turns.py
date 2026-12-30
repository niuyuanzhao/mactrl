"""Explain turn execution: prompt assembly, attempts, retry, cancel and proposal settlement."""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Mapping
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import re
import time
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, StrictBool

from mpcore.fs import write_file_locked
from mpexplainer.native_jsonl import prepare_context_session
from mpexplainer.rewind import go_back, left_turns, settle, shown_attempt, turn_id_of, versions_now
from mpexplainer.runtime import _validate_workspace_read_path
from mptranscripts.sessions import SESSION_ID_RE, head_cwd, tail_titles

EID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_IMAGE_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}
_MAX_IMAGES = 8
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_CONTEXT_REFS = 12
_PEER_QUOTE_CHARS = 4000
_MEMORY_MIN_ANSWER = 40
PEER_FOLLOWUP_QUESTION = "(Reply received from the source session; continuing automatically)"


class AskRequest(BaseModel):
    """Legacy ``/api/explain/ask`` body (unknown legacy hints are ignored, never trusted)."""

    model_config = ConfigDict(extra="ignore")

    question: str
    eid: str | None = None
    turn_id: str | None = None
    source_sid: str = ""
    source_agent_id: str = ""
    turn_uuid: str = ""
    quoted_claim: str = ""
    selected_text: str = ""
    peer_quote: str = ""
    source_label: str = ""
    images: list[dict[str, Any]] | None = None
    context_refs: list[dict[str, Any]] | None = None
    preview_ref: dict[str, Any] | None = None
    preview_candidate_sid: str | None = None
    prior_context: str = ""
    background: StrictBool = False


class ExplainTurnsMixin:
    """Turn lifecycle shared by ask and retry; mixed into ExplainerBundle."""

    @staticmethod
    def _parse_compact_cmd(question: str) -> tuple[bool, str]:
        """Detect a native Claude Code ``/compact [focus]`` turn command."""
        cleaned = (question or "").strip()
        match = re.match(r"^/compact(?:\s+(.*))?$", cleaned, re.I | re.S)
        if not match:
            return False, ""
        return True, (match.group(1) or "").strip()

    def _job_snapshot(self, job: Any, *, eid: str, kind: str, source_sid: str = "",
                      status: str | None = None, error: str = "") -> dict[str, Any]:
        payload = asdict(job)
        state = status or payload["status"]
        now = time.time()
        payload.update({
            "job_id": payload["attempt_id"], "eid": eid, "sid": source_sid, "source_sid": source_sid,
            "kind": kind, "status": state, "stage": state,
            "created_at": payload.get("created_at") or now,
            "updated_at": now,
            "cancellable": state in ("queued", "running"),
        })
        if error:
            payload["error"] = error[:300]
        job_meta = getattr(self, "_job_meta", None)
        if isinstance(job_meta, dict):
            job_meta[payload["job_id"]] = dict(payload)
            while len(job_meta) > 128:
                job_meta.pop(next(iter(job_meta)))
        return payload

    def _load_saved_images(self, image_refs: list[Any]) -> list[dict[str, Any]]:
        """Reload previously saved image assets for retry; raises FileNotFoundError if any asset is missing."""
        blocks: list[dict[str, Any]] = []
        for ref in image_refs or []:
            if isinstance(ref, Mapping):
                fname = str(ref.get("filename") or "").strip()
                mime = str(ref.get("mime") or "image/png").strip().lower()
            else:
                fname = str(ref or "").strip()
                mime = "image/png"
            if not fname:
                continue
            if self._asset_root is None:
                raise FileNotFoundError(f"Cannot retry with original images: asset store unavailable ({fname})")
            target = self._asset_root / os.path.basename(fname)
            if not target.is_file():
                raise FileNotFoundError(f"Cannot retry with original images: missing image asset ({fname})")
            raw = target.read_bytes()
            if mime not in _IMAGE_MIME_EXT:
                ext = target.suffix.lstrip(".").lower()
                mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                        "webp": "image/webp", "gif": "image/gif"}.get(ext, "image/png")
            blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(raw).decode("ascii")},
            })
        return blocks

    def _save_images(self, images: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Store incoming base64 images as content-addressed assets; return (refs, model content blocks)."""
        refs: list[dict[str, Any]] = []
        blocks: list[dict[str, Any]] = []
        for item in (images or [])[:_MAX_IMAGES]:
            if not isinstance(item, Mapping):
                continue
            raw_b64 = str(item.get("data_b64") or item.get("data") or item.get("dataUrl") or "").strip()
            mime = str(item.get("mime") or item.get("media_type") or "").strip().lower()
            if raw_b64.startswith("data:") and "," in raw_b64:
                head, raw_b64 = raw_b64.split(",", 1)
                match = re.match(r"^data:([^;,]+)", head, re.I)
                if match and not mime:
                    mime = match.group(1).strip().lower()
            mime = mime or "image/png"
            if not raw_b64 or mime not in _IMAGE_MIME_EXT:
                raise ValueError("Unsupported or empty image attachment.")
            try:
                raw = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("Image attachment is not valid base64.") from None
            if not raw or len(raw) > _MAX_IMAGE_BYTES:
                raise ValueError("Image attachment size is out of range.")
            name = f"{hashlib.sha256(raw).hexdigest()}.{_IMAGE_MIME_EXT[mime]}"
            if self._asset_root is not None:
                target = self._asset_root / name
                if not target.exists():
                    write_file_locked(target, raw, mode="atomic", file_mode=0o600)
            refs.append({"filename": name, "mime": mime})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime,
                                                       "data": base64.b64encode(raw).decode("ascii")}})
        return refs, blocks

    def _explain_cwd_real(self) -> str:
        cfg = self._runtime.config if self._runtime is not None else self._runtime_config
        if cfg is None:
            return ""
        return os.path.realpath(Path(cfg.cache_dir) / "explain-cwd")

    def _sess_root_path(self) -> Path | None:
        locator = getattr(self._transcript_port, "locator", None)
        if locator is not None and getattr(locator, "sessions_root", None) is not None:
            return Path(locator.sessions_root)
        cfg = self._runtime.config if self._runtime is not None else self._runtime_config
        if cfg is not None and cfg.claude_config_dir is not None:
            return Path(cfg.claude_config_dir).expanduser() / "projects"
        return None

    def _validate_context_refs(self, raw_refs: Any) -> list[dict[str, Any]]:
        """Validate and normalize temporary per-turn context_refs (legacy _validate_context_refs parity)."""
        if raw_refs is None:
            return []
        if not isinstance(raw_refs, list):
            raise ValueError("context_refs must be a list.")
        if len(raw_refs) > _MAX_CONTEXT_REFS:
            raise ValueError(f"At most {_MAX_CONTEXT_REFS} context_refs are allowed per turn.")
        ws_root = self._workspace_root()
        ws_real = os.path.realpath(ws_root)
        explain_cwd_real = self._explain_cwd_real()
        locator = getattr(self._transcript_port, "locator", None)
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in raw_refs:
            if not isinstance(item, Mapping):
                raise ValueError("Each context_refs entry must be an object.")
            kind = str(item.get("kind") or "").strip().lower()
            if kind == "dir":
                rel = str(item.get("rel_path") or "").strip().replace("\\", "/")
                if "\x00" in rel or rel.startswith("/"):
                    raise ValueError(f"Invalid directory path: {rel}")
                target_rel = rel or "."
                ok, reason = _validate_workspace_read_path(ws_root, target_rel)
                if not ok:
                    raise ValueError(f"Directory is outside workspace or restricted: {reason}")
                abs_dir = os.path.realpath(os.path.join(ws_real, target_rel))
                if not os.path.isdir(abs_dir):
                    raise ValueError(f"Directory does not exist: {target_rel}")
                norm_rel = os.path.relpath(abs_dir, ws_real).replace(os.sep, "/")
                if norm_rel == "":
                    norm_rel = "."
                if ("dir", norm_rel) in seen:
                    continue
                seen.add(("dir", norm_rel))
                label = str(item.get("label") or "").strip() or (
                    "workspace" if norm_rel == "." else norm_rel.rsplit("/", 1)[-1]
                )
                out.append({"kind": "dir", "rel_path": norm_rel, "label": label[:120]})
            elif kind == "session":
                sid = str(item.get("sid") or "").strip()
                if not sid or not SESSION_ID_RE.fullmatch(sid):
                    raise ValueError(f"Invalid session id: {sid}")
                if ("session", sid) in seen:
                    continue
                seen.add(("session", sid))
                cwd = ""
                title = ""
                if locator is not None:
                    fp = locator.find_session_file(sid, include_excluded=True)
                    if fp is None:
                        raise ValueError(f"Session not found: {sid}")
                    proj_dir_name = fp.parent.name
                    if locator._is_excluded_dir(proj_dir_name):
                        raise ValueError("Internal explainer session cannot be attached as context.")
                    cwd = head_cwd(fp)
                    if cwd and (locator.is_excluded_cwd(cwd) or (explain_cwd_real and os.path.realpath(cwd) == explain_cwd_real)):
                        raise ValueError("Internal explainer session cannot be attached as context.")
                    custom_t, ai_t = tail_titles(fp)
                    jname = locator.job_name(sid) or ""
                    title = str(
                        custom_t or jname or ai_t or item.get("title") or (os.path.basename(cwd) if cwd else "") or sid[:8]
                    ).strip()
                else:
                    list_fn = getattr(self._transcript_port, "list_sessions", None)
                    sessions = list_fn(limit=200) if callable(list_fn) else []
                    hit = next(
                        (
                            s for s in sessions
                            if isinstance(s, Mapping)
                            and str(s.get("sid") or s.get("session_id") or "").strip() == sid
                        ),
                        None,
                    )
                    if hit is None:
                        raise ValueError(f"Session not found: {sid}")
                    cwd = str(hit.get("project_cwd") or hit.get("cwd") or "").strip()
                    if cwd and explain_cwd_real and os.path.realpath(cwd) == explain_cwd_real:
                        raise ValueError("Internal explainer session cannot be attached as context.")
                    title = str(hit.get("title") or item.get("title") or sid[:8]).strip()
                out.append({"kind": "session", "sid": sid, "title": title[:140], "cwd": cwd[:260]})
            else:
                raise ValueError(f"Unsupported context_refs kind: {kind}")
        return out

    def _resolve_preview_candidate(
        self, full_path: str, requested_sid: str, *, candidate_sid_specified: bool,
    ) -> dict[str, Any] | None:
        """Resolve a preview candidate session server-side; never trust an unverified client sid."""
        port = self._transcript_port
        if port is None:
            return None
        ws_root = self._workspace_root()
        rich_matcher = getattr(port, "match_preview_sessions", None)
        resolved: dict[str, Any]
        if callable(rich_matcher):
            raw = rich_matcher(Path(full_path), workspace_root=ws_root)
            resolved = {
                "candidates": list(raw.get("candidates") or []),
                "complete": bool(raw.get("complete", True)),
                "recommended_sid": str(raw.get("recommended_sid") or ""),
            }
        else:
            matcher = getattr(port, "match", None)
            if callable(matcher):
                cands = [{"sid": str(s)} for s in matcher(Path(full_path)) if str(s)]
                resolved = {
                    "candidates": cands,
                    "complete": True,
                    "recommended_sid": cands[0]["sid"] if len(cands) == 1 else "",
                }
            else:
                return None

        target_sid = requested_sid
        if not candidate_sid_specified and resolved["complete"]:
            target_sid = resolved["recommended_sid"]
        if not target_sid:
            return None
        found = next((c for c in resolved["candidates"] if isinstance(c, Mapping) and str(c.get("sid") or "") == target_sid), None)
        if found is None and candidate_sid_specified:
            single_fn = getattr(port, "match_preview_candidate", None)
            if callable(single_fn):
                single = single_fn(Path(full_path), target_sid, workspace_root=ws_root)
                if isinstance(single, Mapping) and single.get("parents_complete") and single.get("complete"):
                    sc = single.get("candidate")
                    if isinstance(sc, Mapping) and str(sc.get("sid") or "") == target_sid:
                        found = dict(sc)
        if found is None:
            return None
        return dict(found)

    def _preview_section(self, req: AskRequest, *, candidate_sid_specified: bool = False) -> tuple[str, str]:
        """Validate a preview source and resolve any candidate sid server-side."""
        ref = req.preview_ref
        if ref is None:
            return "", ""
        if not isinstance(ref, Mapping) or set(ref) != {"kind", "rel_path"} or ref.get("kind") != "workspace_file":
            raise ValueError("Invalid preview source.")
        rel = ref.get("rel_path")
        if (
            not isinstance(rel, str)
            or not rel
            or len(rel) > 4096
            or "\x00" in rel
            or os.path.isabs(rel)
            or rel.startswith("~")
            or ".." in rel.replace("\\", "/").split("/")
        ):
            raise ValueError("Invalid preview path.")
        ok, reason = _validate_workspace_read_path(self._workspace_root(), rel)
        if not ok:
            raise ValueError(reason)
        full = os.path.realpath(os.path.join(self._workspace_root(), rel))
        rel_clean = os.path.relpath(full, os.path.realpath(self._workspace_root()))
        lines = [
            "[Preview source verified by the host]",
            f"- Workspace relative path: `{rel_clean}`",
            f"- Absolute path (Read / Grep / Glob): `{full}`",
        ]
        if rel_clean.lower().endswith(".pdf"):
            lines.append(f'- This is a PDF; read it with `mcp__ExplainTools__ws_read_pdf(rel_path="{rel_clean}")`.')
        requested_sid = (req.preview_candidate_sid or "").strip()
        if requested_sid and not SESSION_ID_RE.fullmatch(requested_sid):
            raise ValueError("Invalid preview candidate session id.")
        verified_cand = self._resolve_preview_candidate(
            full, requested_sid, candidate_sid_specified=candidate_sid_specified or (req.preview_candidate_sid is not None),
        )
        sid = str(verified_cand.get("sid") or "") if isinstance(verified_cand, Mapping) else ""
        if sid:
            lines.append(f"- Candidate source session for evidence: `{sid}`")
        return "\n".join(lines), sid

    def _workspace_root(self) -> Path:
        cfg = self._runtime.config if self._runtime is not None else self._runtime_config
        if cfg is None:
            raise ValueError("Explainer workspace root is not configured.")
        return Path(cfg.workspace_root)

    def _prior_turn_blocks(self, eid: str, *, before_turn: str | None = None) -> list[str]:
        excluded = self._excluded_turns.get(eid, set())
        deleted = self._gone_turns(eid)
        blocks: list[str] = []
        for ev in self._sessions.get(eid, []):
            tid = str(ev.get("turn_id") or "")
            if before_turn is not None and tid == before_turn:
                break
            if not tid or tid in excluded or tid in deleted or ev.get("status") != "completed":
                continue
            question = str(ev.get("question") or "").strip()
            if question:
                blocks.append(f"[Prior turn {tid}]\nQ: {question}\nA: {str(ev.get('answer') or '').strip()}")
        return blocks

    def _build_native_prompt(
        self,
        eid: str,
        req: Any,
        *,
        before_turn: str | None = None,
        preview_header: str = "",
        include_prior: bool = True,
    ) -> str:
        """Assemble the native user message: native /compact passes through; prior turns only on fresh non-resumed fallback."""
        is_compact, compact_focus = self._parse_compact_cmd(str(getattr(req, "question", "") or ""))
        if is_compact:
            return f"/compact {compact_focus}".strip() if compact_focus else "/compact"
        parts: list[str] = []
        if include_prior:
            prior = self._prior_turn_blocks(eid, before_turn=before_turn)
            if prior:
                parts.append("Prior included explanation turns:\n" + "\n\n".join(prior))
        if preview_header:
            parts.append(preview_header)
        if getattr(req, "source_sid", ""):
            line = f"Source session: {req.source_sid}"
            if getattr(req, "source_agent_id", ""):
                line += f" (subagent {req.source_agent_id})"
            if getattr(req, "turn_uuid", ""):
                line += f", turn {req.turn_uuid}"
            parts.append(line)
        if getattr(req, "source_label", ""):
            parts.append(f"Source label: {req.source_label}")
        if getattr(req, "quoted_claim", ""):
            parts.append(f"Quoted claim: {req.quoted_claim}")
        if getattr(req, "selected_text", ""):
            parts.append(f"Selected text: {req.selected_text}")
        if getattr(req, "peer_quote", ""):
            parts.append(f"Quoted from the source session: {req.peer_quote[:_PEER_QUOTE_CHARS]}")
        if getattr(req, "prior_context", ""):
            parts.append(f"Immediately preceding session context:\n{str(req.prior_context)[:1200]}")
        if getattr(req, "context_refs", None):
            refs = req.context_refs
            parts.append("Context attached for this turn: " + ", ".join(
                str(r.get("sid") or r.get("rel_path") or r.get("path") or "") for r in refs if isinstance(r, Mapping)
            ))
        parts.append(f"Question: {req.question}")
        return "\n\n".join(parts)

    async def _align_runtime_model(
        self, model_alias: str, effort: str, *, runtime: Any | None = None,
    ) -> None:
        rt = runtime if runtime is not None else self._runtime
        if rt is None:
            return
        current = rt.config
        if current.model_alias != model_alias:
            if rt.is_running():
                await rt.set_model(model_alias)
            rt.update_config({"model_alias": model_alias})
        if current.effort != effort:
            if rt.is_running():
                await rt.apply_flag_settings({"effortLevel": effort})
            rt.update_config({"effort": effort})

    def _gone_turns(self, eid: str) -> set[str]:
        """Return the turns that are not part of the stream now: deleted ones and those of a version not shown."""
        return self._deleted_turns.get(eid, set()) | left_turns(self._sessions.get(eid, []))

    def _draft_shown(self, draft: Mapping[str, Any]) -> bool:
        """Return whether a draft card belongs to an answer that is part of the stream now."""
        eid, tid = str(draft.get("eid") or "main"), str(draft.get("turn_id") or "")
        records = self._sessions.get(eid, [])
        record = next((r for r in records if turn_id_of(r) == tid), None) if tid else None
        if record is None:
            return True
        return tid not in left_turns(records) and draft.get("attempt_id") in (None, "", shown_attempt(record))

    def _go_back(self, eid: str, record: dict[str, Any], attempt_id: str) -> None:
        """Return the stream to just before one turn's answer; its draft cards stay with that answer."""
        tid, before = turn_id_of(record), shown_attempt(record)
        for draft in (*self._note_drafts.values(), *self._remediation_drafts.values()):
            if str(draft.get("eid") or "main") == eid and draft.get("turn_id") == tid:
                draft.setdefault("attempt_id", before)
        go_back(self._sessions.get(eid, []), record, attempt_id)

    async def _settle_proposals(self, eid: str, turn_id: str, *, keep: bool) -> None:
        """Read queued proposals off the loop, then stage them as draft cards on the loop."""
        if self._proposals is None:
            return
        record = next((r for r in self._sessions.get(eid, []) if turn_id_of(r) == turn_id), None)
        attempt_id = shown_attempt(record) if record is not None else ""
        events = await asyncio.to_thread(self._proposals.settle, eid, keep=keep)
        for event in events:
            kind = event.get("kind")
            if kind == "note_draft" and isinstance(event.get("draft"), Mapping):
                draft = event["draft"]
                key = next(
                    (k for k, d in self._note_drafts.items()
                     if d.get("eid") == eid and not d.get("approved_rel") and not d.get("dismissed")
                     and self._draft_shown(d)
                     and d["versions"][-1]["rel_path"] == draft.get("rel_path")),
                    str(event.get("id") or uuid4()),
                )
                record = self._stage_note_draft(
                    key, rel_path=str(draft.get("rel_path") or ""), content=str(draft.get("content") or ""),
                    eid=eid, title=str(draft.get("title") or ""),
                )
                self._note_drafts[key].update({
                    "turn_id": turn_id, "attempt_id": attempt_id, "summary": str(draft.get("summary") or ""),
                    "tags": list(draft.get("tags") or []), "cross_links": list(draft.get("cross_links") or []),
                })
                self._emit_engine_event("explain_note_draft", {"eid": eid, "event_id": key, "draft": record})
            elif kind == "remediation_draft":
                record = self._stage_remediation_draft(
                    str(event.get("id") or uuid4()), command=str(event.get("command") or ""),
                    target_sid=str(event.get("target_sid") or ""), eid=eid, turn_id=turn_id,
                    summary=str(event.get("summary") or ""), evidence=str(event.get("evidence") or ""),
                    expected_pid=event.get("expected_pid"), expected_proc_start=event.get("expected_proc_start"),
                )
                self._remediation_drafts[record["event_id"]]["attempt_id"] = attempt_id
                self._emit_engine_event("explain_remediation_draft", {"eid": eid, "proposal": record})

    def _post_turn_memory(self, eid: str, turn_id: str, question: str, answer: str) -> None:
        services = self._knowledge_services
        recorder = getattr(services, "record_turn_memory", None)
        if not callable(recorder) or len(answer.strip()) < _MEMORY_MIN_ANSWER or not question.strip():
            return
        if turn_id in self._excluded_turns.get(eid, set()):
            return

        async def _record() -> None:
            await asyncio.to_thread(recorder, eid=eid, question=question, answer=answer, turn_id=turn_id)

        task = asyncio.get_running_loop().create_task(_record())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _eid_turn_lock(self, eid: str) -> asyncio.Lock:
        lock = self._eid_locks.get(eid)
        if lock is None:
            lock = asyncio.Lock()
            self._eid_locks[eid] = lock
        return lock

    def _plan_turn_session(
        self,
        eid: str,
        *,
        kind: str,
        turn_id: str,
    ) -> dict[str, Any]:
        """Choose live reuse, native resume/fork, JSONL materialization, or fresh session."""
        rev = self._context_revision(eid)
        rt_state = self._runtime_state.get(eid) or {}
        rt_obj = self._runtime_for(eid, create=False)
        live_sid = rt_obj.session_id if (rt_obj is not None and rt_obj.is_running()) else ""
        cur_sid = live_sid or str(rt_state.get("active_session_id") or "")
        sess_root = self._sess_root_path()
        explain_cwd = self._explain_cwd_real()

        all_records = self._sessions.get(eid, [])
        if kind == "retry":
            plan_records = all_records
            before_tid: str | None = turn_id
        else:
            # On ask, exclude only the newly-appended running record for this turn while passing
            # before_turn_id=None so prepare_context_session's fast-path resume is reachable.
            plan_records = [
                rec for rec in all_records
                if str(rec.get("turn_id") or rec.get("event_id") or "").strip() != turn_id
            ]
            before_tid = None
        ctx_plan = prepare_context_session(
            plan_records,
            excluded_turns=self._excluded_turns.get(eid, set()),
            deleted_turns=self._gone_turns(eid),
            runtime_state=rt_state,
            sess_root=sess_root,
            explain_cwd=explain_cwd,
            current_session_id=cur_sid,
            before_turn_id=before_tid,
        )
        origin_sid = str(ctx_plan.get("session_id") or "")
        anchor_uuid = str(ctx_plan.get("anchor_uuid") or "")
        base_context_turns = list(ctx_plan.get("context_turns") or [])

        if kind == "retry":
            self._set_session_key(eid, None)
            if ctx_plan.get("can_native_fork") and origin_sid and anchor_uuid:
                return {
                    "force_restart": True,
                    "session_id": origin_sid,
                    "resume": True,
                    "fork_session": True,
                    "resume_at_uuid": anchor_uuid,
                    "include_prior": False,
                    "context_turns": base_context_turns,
                }
            if ctx_plan.get("materialized") and origin_sid:
                return {
                    "force_restart": True,
                    "session_id": origin_sid,
                    "resume": True,
                    "fork_session": False,
                    "resume_at_uuid": None,
                    "include_prior": False,
                    "context_turns": base_context_turns,
                }
            return {
                "force_restart": True,
                "session_id": str(uuid4()),
                "resume": False,
                "fork_session": False,
                "resume_at_uuid": None,
                "include_prior": True,
                "context_turns": [],
            }

        # Ask path:
        # 1) Live session reuse when eid & context revision unchanged and live process is running.
        live_reuse = (
            self._get_session_key(eid) == (eid, rev)
            and (rt_obj is None or rt_obj.is_running())
            and not bool(rt_state.get("context_dirty"))
        )
        if live_reuse:
            return {
                "force_restart": False,
                "session_id": None,
                "resume": False,
                "fork_session": False,
                "resume_at_uuid": None,
                "include_prior": False,
                "context_turns": base_context_turns,
            }

        # 2) On-disk native session resume or materialized derived session (e.g. after restart or exclusion).
        if ctx_plan.get("resume") and origin_sid:
            self._set_session_key(eid, (eid, rev))
            return {
                "force_restart": bool(ctx_plan.get("materialized")) or (bool(live_sid) and live_sid != origin_sid),
                "session_id": origin_sid,
                "resume": True,
                "fork_session": False,
                "resume_at_uuid": None,
                "include_prior": False,
                "context_turns": base_context_turns,
            }

        # 3) Fresh non-resumed session (no JSONL on disk, or context changed without JSONL slices).
        force_restart, fresh_session = self._claim_runtime_session(eid)
        return {
            "force_restart": force_restart,
            "session_id": fresh_session,
            "resume": False,
            "fork_session": False,
            "resume_at_uuid": None,
            "include_prior": True,
            "context_turns": [],
        }

    async def _settle_queued_cancel(
        self, job: Any, record: dict[str, Any], *, eid: str, turn_id: str, kind: str, source_sid: str,
    ) -> dict[str, Any]:
        self._cancel_requested.discard(job.attempt_id)
        self._running.pop(job.attempt_id, None)
        finished = await asyncio.to_thread(self._engine.cancel_job, job.attempt_id, job.generation)
        error = "Canceled by user."
        if kind != "retry" or record.get("status") != "completed":
            record.update({"status": "canceled", "error": error})
        self._close_attempt(eid, record, job.attempt_id, {}, "canceled", error)
        await asyncio.to_thread(self._write_state_bytes, self._state_payload_bytes())
        snapshot = self._job_snapshot(finished or job, eid=eid, kind=kind, source_sid=source_sid, status="canceled", error=error)
        self._emit_engine_event("explain_job", snapshot)
        self._emit_engine_event("explain_stream_refresh", {"eid": eid, "turn_id": turn_id, "reason": "turn_canceled"})
        return snapshot

    async def enqueue_attempt(
        self, *, eid: str, turn_id: str, job: Any, kind: str, req: AskRequest, preview_header: str,
        image_blocks: list[dict[str, Any]], allowed_sids: frozenset[str], event_record: dict[str, Any],
        model_alias: str, effort: str, source_sid: str = "", background: bool = False,
        inherit_transcript_sids: bool = False,
    ) -> dict[str, Any]:
        """Start a shielded attempt with separate transcript and peer scopes, optionally awaiting it."""
        def _build_prompt(*, include_prior: bool) -> str | list[dict[str, Any]]:
            text = self._build_native_prompt(eid, req, before_turn=turn_id, preview_header=preview_header, include_prior=include_prior)
            return [{"type": "text", "text": text}, *image_blocks] if image_blocks else text

        snapshot = self._job_snapshot(job, eid=eid, kind=kind, source_sid=source_sid, status="running")
        self._emit_engine_event("explain_job", snapshot)
        self._emit_engine_event("explain_stream_refresh", {"eid": eid, "turn_id": turn_id, "reason": "turn_started"})
        task = self._start_attempt_task(self._run_attempt(
            eid=eid, turn_id=turn_id, job=job, kind=kind, prompt_builder=_build_prompt,
            allowed_sids=allowed_sids, event_record=event_record, model_alias=model_alias,
            effort=effort, source_sid=source_sid, inherit_transcript_sids=inherit_transcript_sids,
        ), job, eid)
        if background:
            return {"ok": True, "job": snapshot} if kind == "retry" else {"ok": True, "eid": eid, "turn_id": turn_id, "job": snapshot}
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cjob = self._job_snapshot(job, eid=eid, kind=kind, status="canceled")
            if kind == "retry":
                return {"ok": False, "eid": eid, "turn_id": turn_id, "error": "Canceled by user.", "job": cjob}
            return {"ok": False, "eid": eid, "turn_id": turn_id, "attempt_id": job.attempt_id,
                    "error": "Canceled by user.", "result": "", "blocks": [], "job": cjob}

    def _start_retry_job_or_404(self, turn_id: str) -> Any:
        try:
            return self._engine.start_retry_job(turn_id)
        except LookupError as exc:
            raise FileNotFoundError(str(exc)) from exc

    async def _run_attempt(
        self,
        *,
        eid: str,
        turn_id: str,
        job: Any,
        kind: str,
        prompt: str | list[dict[str, Any]] | None = None,
        prompt_builder: Any = None,
        allowed_sids: frozenset[str],
        event_record: dict[str, Any],
        model_alias: str,
        effort: str,
        source_sid: str = "",
        inherit_transcript_sids: bool = False,
    ) -> dict[str, Any]:
        """Run one attempt through the native runtime and commit its result, failure or cancellation."""
        engine = self._engine
        timeout = self._settings.turn_timeout_s
        canceled = False
        active_context_turns: list[list[str]] = []
        lock = self._eid_turn_lock(eid)
        try:
            await lock.acquire()
        except asyncio.CancelledError:
            await self._settle_queued_cancel(
                job, event_record, eid=eid, turn_id=turn_id, kind=kind, source_sid=source_sid,
            )
            raise
        try:
            if job.attempt_id in self._cancel_requested:
                snapshot = await self._settle_queued_cancel(
                    job, event_record, eid=eid, turn_id=turn_id, kind=kind, source_sid=source_sid,
                )
                return {
                    "ok": False, "eid": eid, "turn_id": turn_id, "attempt_id": job.attempt_id,
                    "session_id": "", "result": "", "error": "Canceled by user.", "blocks": [], "usage": {},
                    "context_warning": "", "job": snapshot,
                }

            plan = await asyncio.to_thread(
                self._plan_turn_session, eid, kind=kind, turn_id=turn_id,
            )
            active_context_turns = list(plan.get("context_turns") or [])
            for att in event_record.get("attempts") or []:
                if att.get("attempt_id") == job.attempt_id:
                    att["context_before"] = active_context_turns
                    if plan.get("resume_at_uuid"):
                        att["resume_anchor_uuid"] = str(plan["resume_at_uuid"])
            resolved_prompt = (
                prompt_builder(include_prior=bool(plan["include_prior"]))
                if callable(prompt_builder)
                else prompt
            )
            if self._proposals is not None:
                await asyncio.to_thread(self._proposals.mark, eid)

            def on_delta(ev: dict[str, Any]) -> None:
                self._emit_engine_event("explain_live_delta", {
                    "eid": eid, "turn_id": turn_id, "attempt_id": job.attempt_id, "blocks": ev.get("blocks", []),
                })

            self._active_attempt_by_eid[eid] = job.attempt_id
            active_runtime: Any | None = None
            try:
                if self._turn_runner is not None:
                    res = await self._turn_runner(
                        resolved_prompt if isinstance(resolved_prompt, str) else str(resolved_prompt),
                        {
                            "eid": eid, "turn_id": turn_id, "attempt_id": job.attempt_id, "source_sid": source_sid,
                            "excluded_turns": sorted(self._excluded_turns.get(eid, set())),
                            "force_restart": plan["force_restart"],
                            "session_id": plan["session_id"],
                            "resume": plan["resume"],
                            "fork_session": plan["fork_session"],
                            "resume_at_uuid": plan["resume_at_uuid"],
                            "on_delta": on_delta,
                        },
                    )
                else:
                    active_runtime = self._runtime_for(eid, create=True)
                    if active_runtime is None:
                        raise RuntimeError("explainer_runtime_unavailable")
                    await self._align_runtime_model(model_alias, effort, runtime=active_runtime)
                    peers = await asyncio.to_thread(self._peer_targets, allowed_sids, event_record)
                    transcript_sids = allowed_sids
                    if inherit_transcript_sids:
                        transcript_sids |= await asyncio.to_thread(self._stream_authorized_sids, eid, before_turn=turn_id)
                    res = await active_runtime.run_turn(
                        resolved_prompt,
                        turn_id=turn_id,
                        session_id=plan["session_id"],
                        resume=plan["resume"],
                        fork_session=plan["fork_session"],
                        resume_at_uuid=plan["resume_at_uuid"],
                        force_restart=plan["force_restart"],
                        allowed_transcript_sids=transcript_sids,
                        allowed_peer_targets=peers,
                        on_delta=on_delta,
                        timeout=timeout,
                    )
            except asyncio.CancelledError:
                self._set_session_key(eid, None)
                self._mark_runtime_dirty(eid)
                if kind != "retry" or event_record.get("status") != "completed":
                    event_record.update({"status": "canceled", "error": "Canceled by user."})
                self._close_attempt(eid, event_record, job.attempt_id, {}, "canceled", "Canceled by user.")
                await asyncio.to_thread(engine.cancel_job, job.attempt_id, job.generation)
                await self._settle_proposals(eid, turn_id, keep=False)
                await asyncio.to_thread(self._write_state_bytes, self._state_payload_bytes())
                self._emit_engine_event("explain_stream_refresh", {"eid": eid, "turn_id": turn_id, "reason": "turn_canceled"})
                raise
            except Exception as exc:
                self._set_session_key(eid, None)
                self._mark_runtime_dirty(eid)
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "result": "", "blocks": []}
            finally:
                if self._active_attempt_by_eid.get(eid) == job.attempt_id:
                    self._active_attempt_by_eid.pop(eid, None)
                canceled = job.attempt_id in self._cancel_requested
                self._cancel_requested.discard(job.attempt_id)
                self._running.pop(job.attempt_id, None)
            if not isinstance(res, Mapping):
                res = {"ok": False, "error": "invalid_runner_result", "result": "", "blocks": []}
            succeeded = res.get("ok") is True and not canceled
            answer = str(res.get("result") or "")
            if succeeded:
                finished = await asyncio.to_thread(engine.complete_job, job.attempt_id, job.generation, answer)
                event_record.update({"answer": answer, "status": "completed", "attempt_id": job.attempt_id,
                                     "active_attempt_id": job.attempt_id})
                if res.get("compact_before"):
                    event_record["compact_before"] = True
                event_record.pop("error", None)
                self._close_attempt(eid, event_record, job.attempt_id, res, "done", "")
                if kind == "retry":
                    current = await asyncio.to_thread(engine.get_turn_state, turn_id)
                    if current is not None and current.attempt_id != job.attempt_id:
                        await asyncio.to_thread(engine.switch_attempt, turn_id, job.attempt_id, expected_rev=current.rev)
                sid_out = str(res.get("session_id") or (active_runtime.session_id if active_runtime is not None else ""))
                new_ctx_turns = [*active_context_turns, [turn_id, job.attempt_id]]
                self._runtime_state[eid] = {
                    "active_session_id": sid_out,
                    "context_turns": new_ctx_turns,
                    "context_dirty": False,
                    "updated_at": time.time(),
                }
                self._set_session_key(eid, (eid, self._context_revision(eid)))
                await self._settle_proposals(eid, turn_id, keep=True)
                self._post_turn_memory(eid, turn_id, str(event_record.get("question") or ""), answer)
                status = "completed"
            else:
                self._set_session_key(eid, None)
                self._mark_runtime_dirty(eid)
                if canceled:
                    finished = await asyncio.to_thread(engine.cancel_job, job.attempt_id, job.generation)
                else:
                    finished = await asyncio.to_thread(engine.fail_job, job.attempt_id, job.generation)
                status = "canceled" if canceled else "failed"
                error = "Canceled by user." if canceled else str(res.get("error") or "turn_failed")
                if kind != "retry" or event_record.get("status") != "completed":
                    event_record.update({"status": status, "error": error[:500]})
                self._close_attempt(eid, event_record, job.attempt_id, res, "canceled" if canceled else "failed", error)
                await self._settle_proposals(eid, turn_id, keep=False)
            await asyncio.to_thread(self._write_state_bytes, self._state_payload_bytes())
            snapshot = self._job_snapshot(finished or job, eid=eid, kind=kind, source_sid=source_sid, status=status,
                                          error="" if succeeded else str(event_record.get("error") or ""))
            self._emit_engine_event("explain_job", snapshot)
            self._emit_engine_event("explain_stream_refresh", {"eid": eid, "turn_id": turn_id, "reason": f"turn_{status}"})
            outcome: dict[str, Any] = {
                "ok": succeeded, "eid": eid, "turn_id": turn_id, "attempt_id": job.attempt_id,
                "session_id": str(res.get("session_id") or ""), "result": answer if succeeded else "",
                "error": "" if succeeded else str(event_record.get("error") or ""),
                "blocks": res.get("blocks") or [], "usage": res.get("usage") or {}, "context_warning": "",
                "job": snapshot,
            }
            return outcome
        finally:
            lock.release()

    def _mark_runtime_dirty(self, eid: str) -> None:
        state = self._runtime_state.setdefault(eid, {})
        state["context_dirty"] = True
        state["updated_at"] = time.time()

    def _peer_targets(self, sids: frozenset[str], record: Mapping[str, Any]) -> frozenset[str]:
        """Sessions this turn may contact with SendMessage: linked sids, the source label and live roster names."""
        targets: set[str] = {sid for sid in sids if sid}
        label = str(record.get("source_label") or "").strip()
        if label and record.get("source_sid"):
            targets.add(label)
        resolve = getattr(self._transcript_port, "resolve_live_session", None)
        for sid in sids:
            row = resolve(sid) if callable(resolve) and sid else None
            if isinstance(row, Mapping):
                targets.update(str(row[k]).strip() for k in ("name", "sessionName", "title")
                               if isinstance(row.get(k), str) and row[k].strip())
        return frozenset(targets)

    async def _record_peer_followup(self, payload: Mapping[str, Any]) -> None:
        """Persist an autonomous follow-up turn the CLI produced after a peer reply (legacy peer_followup)."""
        eid = str(payload.get("eid") or "main")
        turn_id = str(payload.get("turn_id") or f"peer-{uuid4().hex[:10]}")
        blocks = payload.get("blocks") if isinstance(payload.get("blocks"), list) else []
        ok = payload.get("ok") is True and bool(blocks)
        job = await asyncio.to_thread(self._engine.start_job, turn_id)
        model_alias, effort = self._ui_config["model_alias"], self._ui_config["main_effort"]
        record: dict[str, Any] = {
            "event_id": turn_id, "turn_id": turn_id, "attempt_id": job.attempt_id, "question": PEER_FOLLOWUP_QUESTION,
            "answer": "", "status": "running", "source_sid": "", "model_alias": model_alias, "effort": effort,
            "created_at": time.time(), "seq": len(self._sessions.get(eid, [])) + 1,
            "request_snapshot": {"mode": "peer_followup", "trigger_source": "peer_reply",
                                 "question": PEER_FOLLOWUP_QUESTION,
                                 "origin_session_id": str(payload.get("session_id") or "")},
        }
        self._open_attempt(record, job, model_alias=model_alias, effort=effort)
        self._add_turn(eid, record)
        if ok:
            answer = str(payload.get("result") or "")
            await asyncio.to_thread(self._engine.complete_job, job.attempt_id, job.generation, answer)
            record.update({"answer": answer, "status": "completed"})
            self._close_attempt(eid, record, job.attempt_id, payload, "done", "")
        else:
            error = str(payload.get("error") or "peer follow-up produced no answer")
            await asyncio.to_thread(self._engine.fail_job, job.attempt_id, job.generation)
            record.update({"status": "failed", "error": error[:500]})
            self._close_attempt(eid, record, job.attempt_id, payload, "failed", error)
            self._set_session_key(eid, None)
            self._mark_runtime_dirty(eid)
        await self._settle_proposals(eid, turn_id, keep=ok)
        await asyncio.to_thread(self._write_state_bytes, self._state_payload_bytes())
        self._emit_engine_event("explain_stream_refresh", {"eid": eid, "turn_id": turn_id, "reason": "peer_followup"})

    @staticmethod
    def _open_attempt(record: dict[str, Any], job: Any, *, model_alias: str, effort: str) -> None:
        """Append a running attempt entry (legacy attempt shape) to a turn record."""
        now = time.time()
        record.setdefault("attempts", []).append({
            "attempt_id": job.attempt_id, "turn_id": job.turn_id, "version_num": job.generation,
            "session_id": "", "resume_anchor_uuid": "", "user_entry_uuid": "", "assistant_entry_uuid": "",
            "model_alias": model_alias, "effort": effort, "status": "running", "error_text": "",
            "blocks": [], "usage": {}, "compact_before": False, "created_at": now, "finished_at": 0.0,
        })
        if not record.get("active_attempt_id"):
            record["active_attempt_id"] = job.attempt_id

    def _add_turn(self, eid: str, record: dict[str, Any]) -> None:
        """Append a new turn, asked under the versions now shown."""
        records = self._sessions.setdefault(eid, [])
        if versions := versions_now(records):
            record["on_attempts"] = versions
        records.append(record)

    def _close_attempt(self, eid: str, record: dict[str, Any], attempt_id: str, res: Mapping[str, Any], status: str,
                       error: str) -> None:
        for attempt in record.get("attempts") or []:
            if attempt.get("attempt_id") == attempt_id:
                attempt.update({
                    "status": status, "error_text": error[:500],
                    "blocks": list(res.get("blocks") or []), "usage": dict(res.get("usage") or {}),
                    "session_id": str(res.get("session_id") or ""),
                    "user_entry_uuid": str(res.get("user_uuid") or ""),
                    "assistant_entry_uuid": str(res.get("assistant_uuid") or ""),
                    "compact_before": bool(res.get("compact_before") or attempt.get("compact_before")),
                    "finished_at": time.time(),
                })
        settle(self._sessions.get(eid, []), record, attempt_id, answered=status == "done")

    def _start_attempt_task(self, coro: Any, job: Any, eid: str) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._running[job.attempt_id] = (task, eid, job.generation)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def cancel_attempt(self, attempt_id: str) -> bool:
        """Cancel an attempt: interrupt the CLI only if it owns the active turn; otherwise cancel the queued task."""
        entry = self._running.get(attempt_id)
        if entry is None:
            return False
        task, eid, _generation = entry
        self._cancel_requested.add(attempt_id)
        owns_runtime = self._active_attempt_by_eid.get(eid) == attempt_id
        runtime = self._runtime_for(eid, create=False)
        if owns_runtime and runtime is not None and runtime.is_busy():
            try:
                if await runtime.interrupt():
                    return True
            except (RuntimeError, TimeoutError, OSError):
                task.cancel()
                return True
        task.cancel()
        return True

