"""One-shot cutover import of the legacy explain history and explainer switches.

Reads the legacy turn store (``explain_turns.sqlite``) and ``explain_config.json`` strictly
read-only and writes the rewrite's engine database, ``explainer-state.json`` and
``explain-config.json``. Run it once with the workspace stopped; it refuses to overwrite
an existing rewrite history unless ``--replace`` is given.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any

from mpcore.fs import write_file_locked
from mpexplainer.composition import normalize_ui_config, save_ui_config
from mpexplainer.engine import ExplainerEngine
from mpexplainer.settings import ExplainerSettings

_LEGACY_TURNS_DB = "explain_turns.sqlite"
_LEGACY_CONFIG = "explain_config.json"
_LEGACY_KB_CONFIG = "kb_config.json"
_STATUS = {"done": "completed", "failed": "failed", "canceled": "canceled", "running": "failed"}


def _answer_text(blocks_json: str) -> str:
    try:
        blocks = json.loads(blocks_json or "[]")
    except ValueError:
        return ""
    return "".join(
        str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )


def _json_list(raw: str) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _json_dict(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _discover_legacy_vault_dir(legacy_kb_dir: Path) -> Path | None:
    for name in (_LEGACY_CONFIG, _LEGACY_KB_CONFIG):
        cfg_path = legacy_kb_dir / name
        if not cfg_path.is_file():
            continue
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            vault_dir = raw.get("vault_dir")
            if isinstance(vault_dir, str) and vault_dir.strip():
                candidate = Path(vault_dir).expanduser()
                if candidate.is_dir():
                    return candidate
    return None


def _copy_legacy_session_assets(vault_dir: Path, dest_dir: Path, *, replace: bool) -> int:
    src_dir = vault_dir / ".kb-sync" / "assets"
    if not src_dir.is_dir():
        return 0
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for entry in sorted(src_dir.iterdir()):
        if not entry.is_file() or entry.is_symlink() or entry.name.startswith("."):
            continue
        target = dest_dir / entry.name
        if target.exists() and not replace:
            continue
        shutil.copy2(entry, target)
        os.chmod(target, 0o600)
        copied += 1
    return copied


def _extract_note_versions(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    draft = payload.get("draft") if isinstance(payload.get("draft"), dict) else None
    skipped = payload.get("skipped_draft") if isinstance(payload.get("skipped_draft"), dict) else None
    active_draft = draft or skipped
    raw_versions: list[Any] = []
    if active_draft is not None:
        vers = active_draft.get("versions")
        raw_versions = vers if isinstance(vers, list) and vers else [active_draft]
    elif isinstance(payload.get("archived_versions"), list) and payload["archived_versions"]:
        raw_versions = payload["archived_versions"]
    elif payload.get("approved_rel"):
        raw_versions = [{
            "rel_path": str(payload.get("approved_rel") or ""),
            "title": str(payload.get("title") or ""),
            "content": str(payload.get("content") or payload.get("text") or ""),
        }]

    approved_rel = str(payload.get("approved_rel") or "")
    versions: list[dict[str, Any]] = []
    for i, item in enumerate(raw_versions):
        if not isinstance(item, dict):
            continue
        rel_path = str(item.get("rel_path") or approved_rel or "")
        title = str(item.get("title") or "")
        content = str(item.get("content") or "")
        if not (rel_path or title or content):
            continue
        entry: dict[str, Any] = {
            "version": len(versions) + 1,
            "rel_path": rel_path,
            "title": title,
            "content": content,
        }
        if item.get("ts") is not None:
            entry["ts"] = float(item["ts"])
        if isinstance(item.get("cross_links"), list):
            entry["cross_links"] = list(item["cross_links"])
        if "lean_verified" in item:
            entry["lean_verified"] = bool(item["lean_verified"])
        if isinstance(item.get("source"), str) and item["source"]:
            entry["source"] = item["source"]
        versions.append(entry)

    if not versions:
        return [], 1
    raw_active = active_draft.get("active_v") if isinstance(active_draft, dict) else len(versions)
    try:
        active_v = int(raw_active or len(versions))
    except (TypeError, ValueError):
        active_v = len(versions)
    return versions, min(max(1, active_v), len(versions))


def import_legacy_explain_history(
    legacy_kb_dir: Path,
    state_dir: Path,
    *,
    replace: bool = False,
    legacy_vault_dir: Path | None = None,
) -> dict[str, int]:
    """Import legacy turns, attempts, proposals, assets, exclusions and switches; return per-kind counts."""
    db_path = legacy_kb_dir / _LEGACY_TURNS_DB
    state_file = state_dir / "explainer-state.json"
    engine_db = state_dir / "explainer.sqlite3"
    if not db_path.is_file():
        raise FileNotFoundError(f"Legacy explain history not found: {db_path}")
    if not replace and (state_file.exists() or engine_db.exists()):
        raise FileExistsError("The rewrite explain history already exists; pass --replace to rebuild it.")
    if replace:
        for path in (state_file, engine_db, engine_db.with_name(engine_db.name + "-wal"),
                     engine_db.with_name(engine_db.name + "-shm")):
            path.unlink(missing_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    conn = _open_readonly(db_path)
    try:
        turns = conn.execute("SELECT * FROM turns ORDER BY eid, seq").fetchall()
        attempts = conn.execute("SELECT * FROM attempts ORDER BY turn_id, version_num").fetchall()
        proposals = conn.execute("SELECT * FROM proposals ORDER BY created_at").fetchall()
        try:
            rt_rows = conn.execute("SELECT * FROM runtime_state").fetchall()
        except sqlite3.OperationalError:
            rt_rows = []
    finally:
        conn.close()
    by_turn: dict[str, list[sqlite3.Row]] = {}
    for row in attempts:
        by_turn.setdefault(row["turn_id"], []).append(row)

    sessions: dict[str, list[dict[str, Any]]] = {}
    excluded: dict[str, list[str]] = {}
    runtime_state: dict[str, dict[str, Any]] = {}
    for rt in rt_rows:
        eid = str(rt["eid"] or "").strip()
        if eid:
            runtime_state[eid] = {
                "active_session_id": str(rt["active_session_id"] or ""),
                "context_dirty": False,
                "updated_at": float(rt["updated_at"] or 0),
            }
    counts = {"turns": 0, "attempts": 0, "note_drafts": 0, "remediation_drafts": 0}
    engine = ExplainerEngine(engine_db)
    try:
        for turn in turns:
            tid, eid = turn["turn_id"], turn["eid"]
            try:
                snapshot = json.loads(turn["request_snapshot_json"] or "{}")
            except ValueError:
                snapshot = {}
            rows = by_turn.get(tid) or []
            selected_attempt = ""
            active_status, active_answer, active_error = "failed", "", ""
            attempt_entries: list[dict[str, Any]] = []
            for index, row in enumerate(rows):
                job = engine.start_job(tid) if index == 0 else engine.start_retry_job(tid)
                status = _STATUS.get(row["status"], "failed")
                answer = _answer_text(row["blocks_json"])
                attempt_entries.append({
                    "attempt_id": job.attempt_id, "turn_id": tid, "version_num": job.generation,
                    "session_id": str(row["session_id"] or ""), "resume_anchor_uuid": str(row["resume_anchor_uuid"] or ""),
                    "user_entry_uuid": str(row["user_entry_uuid"] or ""),
                    "assistant_entry_uuid": str(row["assistant_entry_uuid"] or ""),
                    "model_alias": str(row["model_alias"] or ""), "effort": str(row["effort"] or ""),
                    "status": "done" if status == "completed" else status, "error_text": str(row["error_text"] or ""),
                    "blocks": _json_list(row["blocks_json"]), "usage": _json_dict(row["usage_json"]),
                    "created_at": float(row["created_at"] or 0), "finished_at": float(row["finished_at"] or 0),
                })
                if status == "completed":
                    engine.complete_job(job.attempt_id, job.generation, answer)
                elif status == "failed":
                    engine.fail_job(job.attempt_id, job.generation)
                else:
                    engine.cancel_job(job.attempt_id, job.generation)
                counts["attempts"] += 1
                if row["attempt_id"] == turn["active_attempt_id"] or (not selected_attempt and index == len(rows) - 1):
                    selected_attempt = job.attempt_id
                    active_status, active_answer, active_error = status, answer, str(row["error_text"] or "")
            if rows:
                state = engine.get_turn_state(tid)
                if state is not None and selected_attempt and state.attempt_id != selected_attempt:
                    engine.switch_attempt(tid, selected_attempt, expected_rev=state.rev)
            event = {
                "event_id": tid,
                "turn_id": tid,
                "attempt_id": selected_attempt,
                "question": str(snapshot.get("question") or ""),
                "answer": active_answer if active_status == "completed" else "",
                "status": active_status,
                "source_sid": str(snapshot.get("source_sid") or ""),
                "source_agent_id": str(snapshot.get("source_agent_id") or ""),
                "turn_uuid": str(snapshot.get("turn_uuid") or ""),
                "quoted_claim": str(snapshot.get("quoted_claim") or ""),
                "selected_text": str(snapshot.get("selected_text") or ""),
                "source_label": str(snapshot.get("source_label") or ""),
                "model_alias": str(snapshot.get("model_alias") or ""),
                "effort": str(snapshot.get("effort") or ""),
                "created_at": float(turn["created_at"] or 0),
                "seq": int(turn["seq"] or 0),
                "request_snapshot": snapshot,
                "attempts": attempt_entries,
                "active_attempt_id": selected_attempt,
                "imported": True,
            }
            if active_status != "completed" and active_error:
                event["error"] = active_error[:500]
            sessions.setdefault(eid, []).append(event)
            if turn["excluded"]:
                excluded.setdefault(eid, []).append(tid)
            counts["turns"] += 1
    finally:
        engine.close()

    note_drafts: dict[str, dict[str, Any]] = {}
    remediation_drafts: dict[str, dict[str, Any]] = {}
    for row in proposals:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if row["kind"] == "note_proposal":
            versions, active_version = _extract_note_versions(payload)
            if not versions:
                continue
            note_drafts[row["proposal_id"]] = {
                "event_id": row["proposal_id"], "eid": row["eid"], "turn_id": row["turn_id"], "versions": versions,
                "active_version": active_version,
                "dismissed": bool(row["skipped"]), "approved_rel": payload.get("approved_rel"),
                "created_at": float(row["created_at"] or 0), "updated_at": float(row["updated_at"] or 0),
            }
            counts["note_drafts"] += 1
        elif row["kind"] == "remediation_draft":
            remediation_drafts[row["proposal_id"]] = {
                "event_id": row["proposal_id"], "proposal_id": row["proposal_id"], "kind": "remediation_draft",
                "eid": row["eid"], "turn_id": row["turn_id"], "summary": str(payload.get("summary") or ""),
                "evidence": str(payload.get("evidence") or ""), "command": str(payload.get("command") or ""),
                "target_sid": str(payload.get("target_sid") or ""), "status": str(row["status"] or "pending"),
                "version": int(row["version"] or 1), "skipped": bool(row["skipped"]),
                "sent": row["status"] == "sent",
            }
            counts["remediation_drafts"] += 1

    state = {
        "excluded_turns": excluded,
        "deleted_turns": {},
        "sessions": sessions,
        "note_drafts": note_drafts,
        "remediation_drafts": remediation_drafts,
        "runtime_state": runtime_state,
    }
    write_file_locked(state_file, json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"),
                      mode="atomic", file_mode=0o600)
    legacy_config = legacy_kb_dir / _LEGACY_CONFIG
    if legacy_config.is_file():
        raw = json.loads(legacy_config.read_text(encoding="utf-8"))
        save_ui_config(state_dir / "explain-config.json",
                       normalize_ui_config(raw if isinstance(raw, dict) else {}, ExplainerSettings()))
        counts["config"] = 1
    resolved_vault = legacy_vault_dir.expanduser() if legacy_vault_dir is not None else _discover_legacy_vault_dir(legacy_kb_dir)
    if resolved_vault is not None:
        copied_assets = _copy_legacy_session_assets(resolved_vault, state_dir / "explainer-assets", replace=replace)
        if copied_assets or legacy_vault_dir is not None:
            counts["assets"] = copied_assets
    return counts


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: ``python -m mpexplainer.migrate --legacy-kb-dir <dir> --state-dir <dir> [--legacy-vault-dir <dir>] [--replace]``."""
    parser = argparse.ArgumentParser(prog="mpexplainer.migrate", description=__doc__)
    parser.add_argument("--legacy-kb-dir", required=True, type=Path,
                        help="Legacy workspace cache 'kb' directory holding explain_turns.sqlite.")
    parser.add_argument("--state-dir", required=True, type=Path, help="Rewrite workspace state directory.")
    parser.add_argument("--legacy-vault-dir", type=Path, default=None,
                        help="Optional legacy KnowledgeVault directory holding .kb-sync/assets/.")
    parser.add_argument("--replace", action="store_true", help="Rebuild an existing rewrite history.")
    args = parser.parse_args(argv)
    counts = import_legacy_explain_history(
        args.legacy_kb_dir.expanduser(),
        args.state_dir.expanduser(),
        replace=args.replace,
        legacy_vault_dir=args.legacy_vault_dir.expanduser() if args.legacy_vault_dir else None,
    )
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
