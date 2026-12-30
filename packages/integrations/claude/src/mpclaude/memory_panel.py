"""Personal memory as the workspace shows it: everything at a glance, one entry or skill in full, and changes by hand.

``call(operation, given)`` is the one entry point, so that the workspace needs to know nothing about the store. It
answers with plain JSON values. A refused change raises ``ValueError``; one that was based on an older value than the
stored one raises ``MemoryChanged`` and changes nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from .memory_hooks import memory_folder, skill_library, upkeep
from .memory_review import recent
from .memory_skills import SKILL_FILE, SkillLibrary
from .memory_store import MACHINE_FILE, MemoryChanged, MemoryNotReady, MemoryRefused, MemoryStore, Source, slug, state_folder
from .memory_sync import copy_due, health, settle

CHANGES = 80
_USER = Source("user")
_CJK = re.compile("[\u3400-\u9fff]")


def call(operation: str, given: Mapping[str, Any] | None = None, *, state: Path | None = None) -> dict[str, Any]:
    """Carry out one operation of the panel; a change is copied and exported at once and answers with the new overview."""
    place = state or state_folder()
    given = given or {}
    try:
        with MemoryStore(place) as store:
            if operation == "overview":
                return _overview(store)
            if operation == "item":
                return _item(store, _text(given, "id"), str(given.get("file") or ""))
            if operation not in _CHANGES:
                raise ValueError(f"unknown operation {operation!r}")
            _CHANGES[operation](store, given)
    except MemoryNotReady:
        return {"ready": False}
    if operation != "settle":
        upkeep(place)
    with MemoryStore(place) as store:
        return _overview(store)


# -- showing -------------------------------------------------------------------------------------------------


def _overview(store: MemoryStore) -> dict[str, Any]:
    versions, archived = {}, []
    if (library := skill_library(store)) is not None:
        with suppress(OSError):  # While the folder is away, show known metadata without enabling writes.
            versions, archived = library.cards(store)
    scopes, entries, skills = store.db.read(lambda c: (
        c.execute("SELECT * FROM nodes WHERE kind = 'scope' AND valid_until IS NULL").fetchall(),
        c.execute("SELECT * FROM nodes WHERE kind IN ('fact', 'rule') ORDER BY pinned DESC, updated_ms DESC").fetchall(),
        c.execute("SELECT * FROM nodes WHERE kind = 'skill' AND valid_until IS NULL ORDER BY title").fetchall()))
    links: dict[str, dict[str, list[str]]] = {}
    for src, rel, dst in store.db.read(lambda c: c.execute("SELECT src, rel, dst FROM edges ORDER BY src, rel, dst").fetchall()):
        links.setdefault(src, {}).setdefault(rel, []).append(dst)
    here = f"machine:{slug(_machine(store.state))}"
    folder, report = memory_folder(store), health(store)
    active, retired = [], []
    for row in entries:
        item = {"id": row["id"], "kind": row["kind"], "title": row["title"], "summary": row["summary"], "more": bool(row["body"] or row["source_quote"]),
                "search_text": f"{row['body']}\n{row['source_quote']}", "pinned": bool(row["pinned"]), "state": row["state"], "updated": row["updated_ms"],
                "requires": links.get(row["id"], {}).get("REQUIRES", []), "excepts": links.get(row["id"], {}).get("EXCEPT", []),
                "cues": links.get(row["id"], {}).get("CUE", [])}
        (active if row["valid_until"] is None else retired).append(item)
    return {
        "ready": True,
        "scopes": [{"id": row["id"], "type": row["scope_type"], "label": scope_label(row), "names": json.loads(row["aliases"]),
                    "here": row["id"] == here, "updated": row["updated_ms"]} for row in scopes],
        "entries": active,
        "retired": retired,
        "skills": [{"name": row["title"], "description": row["summary"], "cues": links.get(row["id"], {}).get("CUE", []), "updated": row["updated_ms"],
                    "base": versions.get(row["title"])} for row in skills],
        "archived_skills": archived,
        "changes": _changes(store, set(versions), {item["handle"] for item in archived}),
        "copy": {"folder": str(folder) if folder else "", "waiting": copy_due(store), "failures": report["copy_failures"], "blocked": report["copy_blocked"]},
        "reviews": [{"at": row["at"], "ended": row["ended"], "said": row.get("said", ""), "calls": len(row.get("calls", ()))} for row in recent(store.state, 5)],
    }


def _machine(state: Path) -> str:
    try:
        return (state / MACHINE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def scope_label(row: Mapping[str, Any]) -> str:
    """What a scope is called on the page: its title, or its first Chinese name when the title is in Latin letters."""
    if row["scope_type"] in ("user", "project", "machine") or _CJK.search(row["title"]):
        return row["title"]
    return next((name for name in json.loads(row["aliases"]) if _CJK.search(name)), row["title"])


def _changes(store: MemoryStore, live: set[str], archives: set[str]) -> list[dict[str, Any]]:
    """The latest changes; only the latest eligible operation of a whole skill can be undone."""
    rows = store.db.read(lambda c: c.execute(
        "SELECT * FROM history WHERE target LIKE 'mem:%' OR target LIKE 'skill:%/%' ORDER BY id DESC LIMIT ?", (CHANGES,)).fetchall())
    latest = set()
    shown = []
    for row in rows:
        entry = row["target"].startswith("mem:")
        before, after = (_said(row[name], entry) for name in ("before", "after"))
        known = after or before or {}
        target, _, file = row["target"].partition("/")
        name = target.removeprefix("skill:")
        eligible = not row["undone"] and (entry or (not row["archive"] and name in live) or
                   (name not in live and row["action"] == "delete" and row["archive"] in archives))
        can_undo = eligible and target not in latest
        if eligible:
            latest.add(target)
        shown.append({"id": row["id"], "token": row["change"], "at": row["at_ms"], "by": row["actor"], "action": row["action"],
                      "undone": bool(row["undone"]) and row["action"] not in ("rollback", "restore"),
                      "target": target, "file": file,
                      "title": known.get("title") or row["target"].removeprefix("skill:").partition("/")[0],
                      "before": before.get("summary", "") if entry and before else "", "after": after.get("summary", "") if entry and after else "",
                      "ended": bool(entry and after and after["valid_until"]), "can_undo": can_undo})
    return shown


def _said(image: str | None, entry: bool) -> dict[str, Any] | None:
    return None if image is None else json.loads(image) if entry else {}


def _item(store: MemoryStore, item: str, file: str) -> dict[str, Any]:
    """One entry with its detail and history, or one file of a skill. Looking at it here does not count as use."""
    if item.startswith("skill:"):
        name = item.removeprefix("skill:")
        seen = _library(store).view(name, file)
        shown = seen if "files" in seen else {**seen, "files": _library(store).view(name)["files"]}
        return {"id": item, "file": shown["file"], "files": shown["files"], "content": shown["content"], "base": shown["base"]}
    row, changes = store.db.read(lambda c: (
        c.execute("SELECT * FROM nodes WHERE id = ? AND kind IN ('fact', 'rule')", (item,)).fetchone(),
        c.execute("SELECT at_ms, actor, action, before, undone FROM history WHERE target = ? ORDER BY id DESC LIMIT 20", (item,)).fetchall()))
    if row is None:
        raise MemoryRefused("gone", f"there is no entry {item}")
    project = store.db.read(lambda c: c.execute("SELECT title FROM nodes WHERE id = ?", (row["source_project"],)).fetchone())
    return {"id": item, "body": row["body"], "quote": row["source_quote"], "from": project[0] if project else "", "since": row["valid_from"], "history": [
        {"at": change["at_ms"], "by": change["actor"], "action": change["action"], "undone": bool(change["undone"]),
         "before": json.loads(change["before"])["summary"] if change["before"] else ""} for change in changes]}


# -- changing ------------------------------------------------------------------------------------------------


def _save(store: MemoryStore, given: Mapping[str, Any]) -> None:
    store.save(None, title=_text(given, "title"), summary=_text(given, "summary"), body=str(given.get("body") or ""), kind=str(given.get("kind") or "rule"),
               requires=_names(given, "requires"), excepts=_names(given, "excepts"), cues=_names(given, "cues"), pinned=bool(given.get("pinned")),
               entry=str(given.get("id") or ""), base=_base(given), source=_USER)


def _retire(store: MemoryStore, given: Mapping[str, Any]) -> None:
    store.retire(_text(given, "id"), base=_base(given), source=_USER)


def _restore(store: MemoryStore, given: Mapping[str, Any]) -> None:
    target, value = _action_target(given, ("id", "handle"))
    if target == "handle":
        _library(store).restore(store, value, base=_skill_base(given), source=_USER)
    else:
        store.restore(value, base=_required_base(given), source=_USER)


def _purge(store: MemoryStore, given: Mapping[str, Any]) -> None:
    target, value = _action_target(given, ("id", "handle", "name"))
    if target == "id":
        store.purge(value, base=_required_base(given))
    else:
        _library(store).purge(store, value if target == "name" else "", handle=value if target == "handle" else "", base=_skill_base(given))


def _action_target(given: Mapping[str, Any], allowed: tuple[str, ...]) -> tuple[str, str]:
    keys = [key for key in ("id", "name", "handle") if key in given]
    if len(keys) != 1 or keys[0] not in allowed:
        raise MemoryRefused("action_target", "select exactly one entry or skill generation")
    return keys[0], _text(given, keys[0])


def _undo(store: MemoryStore, given: Mapping[str, Any]) -> None:
    change_id, token = given.get("id"), given.get("token")
    if type(change_id) is not int or not 0 < change_id < 2**63 or not isinstance(token, str) or not token:
        raise MemoryRefused("undo_id", "a positive history ID and its change token are required")
    row = store.db.read(lambda c: c.execute("SELECT target FROM history WHERE id = ? AND change = ?", (change_id, token)).fetchone())
    if row is None:
        raise MemoryChanged("history")
    target = row[0].partition("/")[0]
    if target.startswith("skill:") and "/" in row[0]:
        _library(store).rollback(store, target.removeprefix("skill:"), _USER, change_id=change_id)
    elif target.startswith("mem:"):
        store.rollback(target, source=_USER, change_id=change_id)
    else:
        raise MemoryRefused("undo_id", "the history ID does not identify an entry or skill file")


def _names_of_scope(store: MemoryStore, given: Mapping[str, Any]) -> None:
    store.rename_scope(_text(given, "id"), _names(given, "names"), base=_base(given), source=_USER)


def _skill(store: MemoryStore, given: Mapping[str, Any]) -> None:
    """Write one skill file, create a skill, or retire a skill directly from its card."""
    action = given.get("action", "write")
    if action not in ("create", "write", "retire"):
        raise MemoryRefused("skill_action", "action must be create, write, or retire")
    library, name, file = _library(store), _text(given, "name"), str(given.get("file") or "")
    if action == "create":
        library.change(store, "create", name, _USER, {"content": _text(given, "content")})
    elif action == "retire":
        library.retire(store, name, base=_skill_base(given), source=_USER)
    elif file and file != SKILL_FILE:
        library.change(store, "write_file", name, _USER, {"file_path": file, "file_content": _text(given, "content"), "base": _skill_base(given)})
    else:
        library.change(store, "patch", name, _USER, {"content": _text(given, "content"), "base": _skill_base(given)})


def _settle(store: MemoryStore, given: Mapping[str, Any]) -> None:
    folder = memory_folder(store)
    if folder is None:
        raise ValueError("no synchronized folder is configured")
    settle(store, folder, keep=_text(given, "keep"))


_CHANGES: dict[str, Callable[[MemoryStore, Mapping[str, Any]], None]] = {
    "save": _save, "retire": _retire, "restore": _restore, "purge": _purge, "undo": _undo, "names": _names_of_scope, "skill": _skill, "settle": _settle}


def _library(store: MemoryStore) -> SkillLibrary:
    library = skill_library(store)
    if library is None:
        raise ValueError("no skill folder is configured")
    return library


def _text(given: Mapping[str, Any], name: str) -> str:
    value = given.get(name)
    if not isinstance(value, str) or not value.strip():
        raise MemoryRefused("missing", f"{name} is required")
    return value


def _names(given: Mapping[str, Any], name: str) -> Sequence[str]:
    values = given.get(name) or []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError(f"{name} must be a list of texts")
    return values


def _base(given: Mapping[str, Any]) -> int | None:
    base = given.get("base")
    if base is not None and type(base) is not int:
        raise ValueError("base must be the time of the value that was edited")
    return base


def _required_base(given: Mapping[str, Any]) -> int:
    base = given.get("base")
    if type(base) is not int:
        raise MemoryRefused("base_required", "the entry version is required")
    return base


def _skill_base(given: Mapping[str, Any]) -> str:
    base = given.get("base")
    if not isinstance(base, str) or not base:
        raise MemoryRefused("base_required", "the skill version is required")
    return base
