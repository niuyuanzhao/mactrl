"""Append-only plain-text memory events kept inside the vault root.

Layout (syncable truth, shared with the legacy implementation):
``<vault_dir>/.kb-sync/memory/events-YYYY-MM.jsonl``; tombstone lines (``op_type: DELETE``)
retire earlier events.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid



def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class MemoryLog:
    """Read, append and retire memory events; tombstones (``op_type: DELETE``) hide earlier events."""

    def __init__(self, vault_dir: Path) -> None:
        self._root = Path(vault_dir)
        self._memory_dir = self._root / ".kb-sync" / "memory"
        self._lock = threading.Lock()

    @property
    def memory_dir(self) -> Path:
        """Return the directory holding the monthly event logs."""
        return self._memory_dir

    def _raw_events(self) -> list[dict[str, Any]]:
        raw: list[dict[str, Any]] = []
        try:
            names = sorted(n for n in os.listdir(self._memory_dir) if n.endswith(".jsonl"))
        except FileNotFoundError:
            return []
        for name in names:
            for line in (self._memory_dir / name).read_text(encoding="utf-8").splitlines():
                try:
                    event = json.loads(line) if line.strip() else None
                except ValueError:
                    continue
                if isinstance(event, dict):
                    raw.append(event)
        return raw

    @staticmethod
    def _tombstones(raw: list[dict[str, Any]]) -> dict[str, str]:
        dead: dict[str, str] = {}
        for event in raw:
            if event.get("op_type") == "DELETE" and isinstance(event.get("deletes"), list):
                for target in event["deletes"]:
                    if isinstance(target, str):
                        dead.setdefault(target, str(event.get("reason") or ""))
        return dead

    def events(self) -> list[dict[str, Any]]:
        """Return live (non-tombstoned, non-quarantined) events, oldest log first."""
        raw = self._raw_events()
        dead = self._tombstones(raw)
        return [
            ev for ev in raw
            if ev.get("op_type") != "DELETE" and not ev.get("quarantined") and str(ev.get("id") or "") not in dead
        ]

    def timeline(self, limit: int = 40, *, for_model: bool = False,
                 excluded: frozenset[str] = frozenset(),
                 excluded_turns: frozenset[str] | None = frozenset()) -> list[dict[str, Any]]:
        """Return the epistemic timeline newest first; superseded and excluded-turn events are hidden when for_model."""
        raw = self._raw_events()
        dead = self._tombstones(raw)
        items: list[dict[str, Any]] = []
        for event in reversed(raw):
            if event.get("op_type") == "DELETE" or event.get("quarantined"):
                continue
            event_id = str(event.get("id") or "")
            reason = dead.get(event_id)
            if reason is not None and (for_model or reason != "superseded"):
                continue
            if for_model:
                if event_id in excluded:
                    continue
                origin_ev = str(event.get("source_event_id") or "").strip()
                if origin_ev:
                    if excluded_turns is None:
                        continue
                    norm_ev = origin_ev.removesuffix(":user").removesuffix(":assistant")
                    if norm_ev in excluded_turns:
                        continue
            item = {
                "id": event_id, "ts": event.get("ts", ""), "op_type": event.get("op_type") or "ADD",
                "kind": event.get("kind", ""), "title": event.get("title", ""), "domain": event.get("domain", ""),
                "content": event.get("content", ""), "previous": event.get("previous", ""),
                "evidence_quote": event.get("evidence_quote", ""), "rag_excluded": event_id in excluded,
            }
            if reason == "superseded":
                item["superseded"] = True
            items.append(item)
        items.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
        return items[:limit]

    def _write_line(self, event: dict[str, Any]) -> None:
        self._memory_dir.mkdir(parents=True, exist_ok=True)
        target = self._memory_dir / f"events-{datetime.now().strftime('%Y-%m')}.jsonl"
        # One O_APPEND write per event; no lock file is created inside the synced vault.
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def append(self, *, kind: str, content: str, title: str = "", domain: str = "", source_id: str = "",
               tags: list[str] | None = None, source_event_id: str = "", evidence_quote: str = "",
               op_type: str = "", previous: str = "") -> dict[str, Any] | None:
        """Append one event unless its content is empty or an identical live event already exists."""
        text = (content or "").strip()
        if not text:
            return None
        clean_title = (title or "").strip()
        event: dict[str, Any] = {"id": str(uuid.uuid4()), "ts": _now_iso()}
        if op_type:
            event["op_type"] = op_type
        event.update({
            "kind": kind,
            "title": clean_title,
            "domain": (domain or "").strip(),
            "tags": list(tags or []),
            "source_id": source_id,
            "content": text,
            "previous": (previous or "").strip(),
            "evidence_quote": (evidence_quote or "").strip(),
            "source_event_id": (source_event_id or "").strip(),
            "quarantined": False,
            "sha256": _sha256_text(f"{op_type}|{kind}|{clean_title}|{text}" if op_type else f"{kind}|{clean_title}|{text}"),
        })
        with self._lock:
            if any(ev.get("sha256") == event["sha256"] for ev in self.events()):
                return None
            self._write_line(event)
        return event

    def delete_by_content(self, text: str, *, kinds: tuple[str, ...] | None = None,
                          reason: str = "removed") -> list[str]:
        """Retire live events whose content equals ``text`` with one tombstone line; return their ids."""
        target = (text or "").strip()
        if not target:
            return []
        with self._lock:
            ids = list(dict.fromkeys(
                str(ev["id"]) for ev in self.events()
                if ev.get("id") and str(ev.get("content") or "").strip() == target
                and (kinds is None or ev.get("kind") in kinds)
            ))
            if ids:
                self._write_line({"id": str(uuid.uuid4()), "ts": _now_iso(), "op_type": "DELETE", "kind": "tombstone",
                                  "reason": reason, "deletes": ids, "content": "", "quarantined": False})
        return ids
