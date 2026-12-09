"""Learner profile (``.kb-sync/profile/learner-profile.yaml``) and its epistemic operations.

Every mutation reads the profile first: a profile file that exists but cannot be parsed raises
ProfileReadError and nothing is written, so a damaged file is never replaced by a default.
Memory events (and tombstones that retire them) go to the vault's monthly event log.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid

import yaml

from mpcore.fs import write_file_locked
from mpknowledge.memory import MemoryLog

DEFAULT_PROFILE: dict[str, Any] = {
    "version": 2,
    "updated_at": "",
    "mental_models": {},
    "open_threads": [],
    "epistemic_links": [],
    "style_preferences": [],
    "implicit_signals": [],
    "notation_preferences": [],
    "learning_gaps": [],
    "mastery": {},
    "profile_meta": {"evidence": {}},
}
PROFILE_LIST_KINDS = ("style_preference", "implicit_signal", "notation_preference", "learning_gap")
_LIST_TARGETS = {
    "style_preference": ("style_preferences", 40),
    "implicit_signal": ("implicit_signals", 40),
    "notation_preference": ("notation_preferences", 30),
    "learning_gap": ("learning_gaps", 40),
}
_ENTRY_LISTS = {
    **{kind: target for kind, (target, _cap) in _LIST_TARGETS.items()},
    **{target: target for target, _cap in _LIST_TARGETS.values()},
}
_PROFILE_LISTS = ("style_preferences", "implicit_signals", "notation_preferences", "learning_gaps", "open_threads",
                  "epistemic_links")


class ProfileReadError(RuntimeError):
    """The profile file exists but is unreadable or not a YAML mapping; nothing may be saved over it."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class LearnerProfile:
    """Read-modify-write access to the learner profile with legacy operation semantics."""

    def __init__(self, vault_dir: Path, memory: MemoryLog) -> None:
        self._path = Path(vault_dir) / ".kb-sync" / "profile" / "learner-profile.yaml"
        self._quarantine = Path(vault_dir) / ".kb-sync" / "quarantine"
        self._memory = memory
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        """Return the profile YAML path."""
        return self._path

    def get(self) -> dict[str, Any]:
        """Return the profile merged over defaults; the default only when the file is absent."""
        if not os.path.lexists(self._path):
            return copy.deepcopy(DEFAULT_PROFILE)
        try:
            data = yaml.safe_load(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise ProfileReadError(f"Cannot read {self._path.name}: {type(exc).__name__}") from exc
        if not isinstance(data, dict):
            raise ProfileReadError(f"{self._path.name} is not a YAML mapping (got {type(data).__name__}).")
        out = copy.deepcopy(DEFAULT_PROFILE)
        out.update(data)
        for key in _PROFILE_LISTS:
            if not isinstance(out.get(key), list):
                out[key] = []
        for key in ("mental_models", "mastery"):
            if not isinstance(out.get(key), dict):
                out[key] = {}
        meta = out.get("profile_meta") if isinstance(out.get("profile_meta"), dict) else {}
        if not isinstance(meta.get("evidence"), dict):
            meta["evidence"] = {}
        out["profile_meta"] = meta
        return out

    @staticmethod
    def _normalize_turn_id(raw_id: Any) -> str:
        if not isinstance(raw_id, str):
            return ""
        text = raw_id.strip()
        for suffix in (":user", ":assistant"):
            if text.endswith(suffix):
                return text[: -len(suffix)]
        return text

    def get_model_profile(self, *, excluded_turns: frozenset[str] | None = None) -> dict[str, Any]:
        """Hide profile entries attributable to excluded explain turns without modifying the vault file.

        When ``excluded_turns`` is ``None`` (exclusion state unreadable), every entry citing an
        explain event fails closed and is omitted.
        """
        profile = self.get()
        if excluded_turns is not None and not excluded_turns:
            return profile

        def _origin_excluded(origin: Any) -> bool:
            if not isinstance(origin, dict):
                return False
            ev = origin.get("source_event_id") or origin.get("event_id")
            if not isinstance(ev, str) or not ev.strip():
                return False
            if excluded_turns is None:
                return True
            return self._normalize_turn_id(ev) in excluded_turns

        evidence = profile["profile_meta"]["evidence"]
        hidden_evidence = {k for k, origin in evidence.items() if _origin_excluded(origin)}
        profile["profile_meta"]["evidence"] = {k: v for k, v in evidence.items() if k not in hidden_evidence}
        for key in ("style_preferences", "implicit_signals", "notation_preferences", "learning_gaps"):
            profile[key] = [x for x in profile[key] if not isinstance(x, str) or x not in hidden_evidence]
        profile["mastery"] = {
            k: v for k, v in profile["mastery"].items()
            if f"mastery:{k}" not in hidden_evidence and not _origin_excluded(v)
        }
        hidden_models = {k for k, v in profile["mental_models"].items() if _origin_excluded(v)}
        profile["mental_models"] = {k: v for k, v in profile["mental_models"].items() if k not in hidden_models}
        profile["open_threads"] = [x for x in profile["open_threads"] if not _origin_excluded(x)]
        profile["epistemic_links"] = [
            x for x in profile["epistemic_links"]
            if isinstance(x, dict) and not _origin_excluded(x)
            and x.get("src") not in hidden_models and x.get("dst") not in hidden_models
        ]
        return profile

    def compact(self, *, excluded_turns: frozenset[str] | None = frozenset()) -> dict[str, Any]:
        """Return the bounded model-facing profile summary (filtered by excluded turns, no evidence metadata)."""
        profile = self.get_model_profile(excluded_turns=excluded_turns)
        out: dict[str, Any] = {}
        for key in ("mental_models", "open_threads", "epistemic_links", "style_preferences", "implicit_signals",
                    "notation_preferences", "learning_gaps", "mastery"):
            value = profile.get(key)
            out[key] = value[-12:] if isinstance(value, list) else dict(list((value or {}).items())[:24])
        return out

    def save(self, profile: dict[str, Any]) -> None:
        """Atomically write the profile (no companion lock file inside the synced vault)."""
        profile["updated_at"] = _now_iso()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = yaml.safe_dump(profile, allow_unicode=True, sort_keys=False).encode("utf-8")
        with self._lock:
            write_file_locked(self._path, data, mode="atomic", already_locked=True)

    def record_event(self, *, kind: str, content: str, title: str = "", domain: str = "", tags: list[str] | None = None,
                     source_id: str = "", quarantined: bool = False, mastery_concept: str = "",
                     mastery_level: str = "", evidence_quote: str = "", source_event_id: str = "",
                     replaces: list[str] | None = None) -> dict[str, Any]:
        """Record one memory event and fold it into the profile lists, evidence and mastery (legacy rules)."""
        text = (content or "").strip()
        event = {
            "id": str(uuid.uuid4()), "ts": _now_iso(), "kind": kind, "title": (title or "").strip(),
            "domain": (domain or "").strip(), "tags": list(tags or []), "source_id": source_id, "content": text,
            "evidence_quote": (evidence_quote or "").strip(), "source_event_id": (source_event_id or "").strip(),
            "quarantined": bool(quarantined),
        }
        if not text:
            return event
        with self._lock:
            if quarantined:
                self._quarantine.mkdir(parents=True, exist_ok=True)
                target = self._quarantine / f"hallucinations-{datetime.now().strftime('%Y-%m')}.jsonl"
                fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                try:
                    os.write(fd, (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
                return event
            profile = self.get()
            for old in (str(x or "").strip() for x in replaces or []):
                if old:
                    self._memory.delete_by_content(old, reason="superseded")
            appended = self._memory.append(
                kind=kind, content=text, title=title, domain=domain, source_id=source_id, tags=tags,
                source_event_id=event["source_event_id"], evidence_quote=event["evidence_quote"],
            )
            if appended is not None:
                event = appended
            evidence = profile["profile_meta"]["evidence"]
            changed = False
            for old in (str(x or "").strip() for x in replaces or []):
                if not old:
                    continue
                for key in ("style_preferences", "implicit_signals", "notation_preferences", "learning_gaps"):
                    if old in profile[key]:
                        profile[key] = [x for x in profile[key] if x != old]
                        changed = True
                mastery_key = old[8:] if old.startswith("mastery:") else old
                if profile["mastery"].pop(mastery_key, None) is not None:
                    changed = True
                for key in (old, f"mastery:{mastery_key}"):
                    if evidence.pop(key, None) is not None:
                        changed = True
            if kind in _LIST_TARGETS:
                key, cap = _LIST_TARGETS[kind]
                if text not in profile[key]:
                    profile[key] = (profile[key] + [text])[-cap:]
                    changed = True
                if event.get("evidence_quote") or event.get("source_event_id"):
                    evidence[text] = {"kind": kind, "quote": str(event.get("evidence_quote") or "")[:300],
                                      "event_id": event.get("source_event_id", ""), "domain": event.get("domain", ""),
                                      "ts": event["ts"]}
                    changed = True
            if mastery_concept and mastery_level:
                profile["mastery"][mastery_concept] = {"level": mastery_level, "domain": event.get("domain", ""),
                                                       "updated_at": event["ts"]}
                if event.get("evidence_quote") or event.get("source_event_id"):
                    evidence[f"mastery:{mastery_concept}"] = {
                        "kind": "mastery", "quote": str(event.get("evidence_quote") or "")[:300],
                        "event_id": event.get("source_event_id", ""), "domain": event.get("domain", ""),
                        "ts": event["ts"],
                    }
                changed = True
            if changed:
                self.save(profile)
        return event

    def _log(self, *, kind: str, title: str, domain: str, content: str, eid: str, quote: str, event_id: str,
             op_type: str, previous: str = "") -> None:
        self._memory.append(kind=kind, title=title, domain=domain, content=content, source_id=eid,
                            evidence_quote=quote, source_event_id=event_id, op_type=op_type, previous=previous)

    def apply_epistemic_ops(self, ops: list[dict[str, Any]], *, eid: str = "", event_id: str = "") -> dict[str, Any]:
        """Apply UPSERT/SUPERSEDE_MENTAL_MODEL, OPEN/RESOLVE_THREAD, LINK_CONCEPTS and UPSERT/SUPERSEDE_PREF."""
        if not ops:
            return self.get()
        with self._lock:
            profile = self.get()
            evidence = profile["profile_meta"]["evidence"]
            changed = False
            now = _now_iso()
            for raw in ops:
                if not isinstance(raw, dict):
                    continue
                op = str(raw.get("op") or "").strip().upper()
                quote = str(raw.get("evidence_quote") or "").strip()
                domain = str(raw.get("domain") or "").strip()
                if op in ("UPSERT_MENTAL_MODEL", "SUPERSEDE_MENTAL_MODEL"):
                    changed |= self._upsert_model(profile, raw, domain, quote, eid, event_id, now)
                elif op == "OPEN_THREAD":
                    changed |= self._open_thread(profile, raw, domain, quote, eid, event_id, now)
                elif op == "RESOLVE_THREAD":
                    changed |= self._resolve_thread(profile, raw, domain, quote, eid, event_id, now)
                elif op == "LINK_CONCEPTS":
                    changed |= self._link(profile, raw, domain, quote, eid, event_id, now)
                elif op in ("UPSERT_PREF", "SUPERSEDE_PREF"):
                    changed |= self._upsert_pref(profile, evidence, raw, domain, quote, eid, event_id, now)
            if changed:
                self.save(profile)
            return self.get()

    def _upsert_model(self, profile, raw, domain, quote, eid, event_id, now) -> bool:
        concept = str(raw.get("concept") or raw.get("title") or "").strip()
        summary = str(raw.get("summary") or raw.get("understanding") or raw.get("content") or "").strip()
        if not concept or not summary:
            return False
        previous = profile["mental_models"].get(concept) or {}
        previous_summary = str(previous.get("summary") or "")
        if previous_summary:
            self._memory.delete_by_content(previous_summary, kinds=("mental_model",), reason="superseded")
        links_in = raw.get("links_to") if isinstance(raw.get("links_to"), list) else []
        links = list(dict.fromkeys([*(previous.get("links_to") or []),
                                    *(str(x).strip() for x in links_in if str(x).strip())]))[:16]
        profile["mental_models"][concept] = {
            "concept": concept, "domain": domain or str(previous.get("domain") or ""), "summary": summary,
            "links_to": links, "evidence_quote": quote[:300], "source_event_id": event_id,
            "created_at": str(previous.get("created_at") or now), "updated_at": now,
        }
        for target in links:
            if target != concept and not any(e.get("src") == concept and e.get("dst") == target
                                             for e in profile["epistemic_links"]):
                profile["epistemic_links"].append({"src": concept, "dst": target, "rel_type": "connects",
                                                   "rationale": "", "created_at": now})
        self._log(kind="mental_model", title=f"Mental model: {concept}", domain=domain or str(previous.get("domain") or ""),
                  content=summary, eid=eid, quote=quote, event_id=event_id,
                  op_type="UPDATE" if previous_summary else "ADD", previous=previous_summary)
        return True

    def _open_thread(self, profile, raw, domain, quote, eid, event_id, now) -> bool:
        thread = str(raw.get("thread") or raw.get("content") or "").strip()
        if not thread or any(x.get("thread") == thread and x.get("status") == "open" for x in profile["open_threads"]):
            return False
        related = [str(x).strip() for x in raw.get("related_concepts") or [] if str(x).strip()]
        profile["open_threads"] = (profile["open_threads"] + [{
            "id": "th-" + uuid.uuid4().hex[:8], "thread": thread, "domain": domain, "status": "open", "resolution": "",
            "related_concepts": related, "evidence_quote": quote[:300], "source_event_id": event_id,
            "created_at": now, "resolved_at": "",
        }])[-60:]
        self._log(kind="open_thread", title=f"Open thread ({domain or 'research'})", domain=domain, content=thread,
                  eid=eid, quote=quote, event_id=event_id, op_type="ADD")
        return True

    def _resolve_thread(self, profile, raw, domain, quote, eid, event_id, now) -> bool:
        thread = str(raw.get("thread") or raw.get("target") or "").strip()
        resolution = str(raw.get("resolution") or raw.get("summary") or raw.get("content") or "Resolved in discussion").strip()
        related = [str(x).strip() for x in raw.get("related_concepts") or [] if str(x).strip()]
        matched = next((item for item in profile["open_threads"] if item.get("status") == "open" and (
            item.get("id") == thread or item.get("thread") == thread
            or (thread and thread.lower() in str(item.get("thread") or "").lower()))), None)
        if matched is not None:
            matched.update({"status": "resolved", "resolution": resolution, "resolved_at": now})
            if related:
                matched["related_concepts"] = list(dict.fromkeys([*(matched.get("related_concepts") or []), *related]))
        elif thread:
            profile["open_threads"].append({
                "id": "th-" + uuid.uuid4().hex[:8], "thread": thread, "domain": domain, "status": "resolved",
                "resolution": resolution, "related_concepts": related, "evidence_quote": quote[:300],
                "source_event_id": event_id, "created_at": now, "resolved_at": now,
            })
        for gap in (str(x or "").strip() for x in raw.get("replaces") or []):
            if gap in profile["learning_gaps"]:
                profile["learning_gaps"] = [x for x in profile["learning_gaps"] if x != gap]
                self._memory.delete_by_content(gap, kinds=("learning_gap",), reason="superseded")
        self._log(kind="thread_resolved", title=f"Resolved: {thread or resolution[:30]}", domain=domain,
                  content=f"{thread} → {resolution}".strip(" →"), eid=eid, quote=quote, event_id=event_id,
                  op_type="RESOLVE")
        return True

    def _link(self, profile, raw, domain, quote, eid, event_id, now) -> bool:
        src, dst = str(raw.get("src") or "").strip(), str(raw.get("dst") or "").strip()
        rel_type = str(raw.get("rel_type") or "connects").strip()
        rationale = str(raw.get("rationale") or "").strip()
        if not src or not dst or src == dst or any(
            e.get("src") == src and e.get("dst") == dst and e.get("rel_type") == rel_type for e in profile["epistemic_links"]
        ):
            return False
        profile["epistemic_links"] = (profile["epistemic_links"] + [
            {"src": src, "dst": dst, "rel_type": rel_type, "rationale": rationale, "created_at": now}])[-150:]
        self._log(kind="concept_link", title=f"Concept link: {src} ↔ {dst}", domain=domain,
                  content=f"{src} --[{rel_type}]--> {dst}" + (f": {rationale}" if rationale else ""),
                  eid=eid, quote=quote, event_id=event_id, op_type="LINK")
        return True

    def _upsert_pref(self, profile, evidence, raw, domain, quote, eid, event_id, now) -> bool:
        kind = str(raw.get("kind") or "style_preference").strip()
        content = str(raw.get("content") or "").strip()
        replaces = raw.get("replaces") if isinstance(raw.get("replaces"), list) else []
        if kind not in _LIST_TARGETS or not content:
            return False
        key, cap = _LIST_TARGETS[kind]
        changed = False
        for old in (str(x or "").strip() for x in replaces):
            if not old:
                continue
            for list_key in ("style_preferences", "implicit_signals", "notation_preferences", "learning_gaps"):
                if old in profile[list_key]:
                    profile[list_key] = [x for x in profile[list_key] if x != old]
                    changed = True
            evidence.pop(old, None)
            self._memory.delete_by_content(old, kinds=PROFILE_LIST_KINDS, reason="superseded")
        if content not in profile[key]:
            profile[key] = (profile[key] + [content])[-cap:]
            changed = True
        if quote or event_id:
            evidence[content] = {"kind": kind, "quote": quote[:300], "event_id": event_id, "domain": domain, "ts": now}
            changed = True
        previous = "; ".join(str(x) for x in replaces if x)
        self._log(kind=kind, title=f"Preference ({kind})", domain=domain, content=content, eid=eid, quote=quote,
                  event_id=event_id, op_type="SUPERSEDE" if previous else "ADD", previous=previous)
        return changed

    def update_entry(self, *, action: str, kind: str = "", item: str = "", mastery_key: str = "",
                     mental_model_key: str = "", thread_id: str = "", resolution: str = "") -> dict[str, Any]:
        """Remove, resolve or add one profile entry (mental model, thread, mastery or preference list item)."""
        with self._lock:
            profile = self.get()
            act = (action or "").strip().lower()
            evidence = profile["profile_meta"]["evidence"]
            if act == "remove":
                if mental_model_key:
                    old = profile["mental_models"].pop(mental_model_key, None)
                    if old:
                        self._memory.delete_by_content(str(old.get("summary") or ""), kinds=("mental_model",))
                        profile["epistemic_links"] = [e for e in profile["epistemic_links"]
                                                      if mental_model_key not in (e.get("src"), e.get("dst"))]
                        self.save(profile)
                elif thread_id:
                    old = next((t for t in profile["open_threads"] if t.get("id") == thread_id), None)
                    profile["open_threads"] = [t for t in profile["open_threads"] if t.get("id") != thread_id]
                    if old:
                        self._memory.delete_by_content(str(old.get("thread") or ""), kinds=("open_thread",))
                        self.save(profile)
                elif mastery_key:
                    if profile["mastery"].pop(mastery_key, None) is not None:
                        evidence.pop(f"mastery:{mastery_key}", None)
                        self.save(profile)
                elif kind in _ENTRY_LISTS:
                    key = _ENTRY_LISTS[kind]
                    if item in profile[key]:
                        profile[key] = [x for x in profile[key] if x != item]
                        evidence.pop(item, None)
                        self.save(profile)
                    self._memory.delete_by_content(item, kinds=(key[:-1],))
                else:
                    raise ValueError("Unknown profile field.")
            elif act == "resolve" and thread_id:
                for thread in profile["open_threads"]:
                    if thread.get("id") == thread_id:
                        thread.update({"status": "resolved", "resolution": (resolution or "Clarified").strip(),
                                       "resolved_at": _now_iso()})
                        self.save(profile)
                        break
            elif act == "add":
                key = _ENTRY_LISTS.get(kind, "style_preferences")
                value = (item or "").strip()
                if not value:
                    raise ValueError("Entry content must not be empty.")
                if value not in profile[key]:
                    profile[key].append(value)
                    self.save(profile)
            else:
                raise ValueError("Unsupported profile action.")
            return self.get()
