"""Skills of personal memory: folders with a ``SKILL.md`` that say how to do one class of work.

The files are the originals and may be edited by hand; the store only keeps their names, descriptions and the scopes
that call for them. Every write through this module needs a current view of the file it changes, and keeps the old text.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from mpcore.fs import ensure_local, file_lock, stat_passive, write_file_locked

from .memory_store import MemoryRefused, MemoryStore, Source, refuse_private

SKILL_FILE = "SKILL.md"
FOLDERS = ("references", "templates", "scripts", "assets")
ARCHIVE = ".archive"
ACTIONS = ("create", "patch", "write_file", "remove_file", "delete")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_FRONTMATTER = re.compile(r"\ufeff?---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)(.*)", re.DOTALL)
_DESCRIPTION_LIMIT, _TEXT_LIMIT, _FILE_LIMIT = 1024, 100_000, 1024 * 1024


class SkillLibrary:
    """The skill folders below ``root``. One instance lives as long as its session, because it remembers what was viewed."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._seen: dict[Path, str] = {}

    # -- reading ---------------------------------------------------------------------------------------------

    def index(self) -> dict[str, tuple[str, tuple[str, ...]] | None]:
        """Each skill's description and scopes, or None for one whose file cannot be read or understood now."""
        found: dict[str, tuple[str, tuple[str, ...]] | None] = {}
        if not self.root.is_dir():
            return found
        for folder in sorted(self.root.iterdir()):
            file = folder / SKILL_FILE
            state = stat_passive(file).status
            if folder.name.startswith(".") or state == "missing":
                continue
            try:
                found[folder.name] = _parse(file.read_text(encoding="utf-8")) if state == "ok" and _NAME.fullmatch(folder.name) else None
            except (OSError, ValueError):
                found[folder.name] = None
        return found

    def sync(self, store: MemoryStore) -> list[str]:
        """Bring the store's list of skills up to date. Nothing is retired while the folder itself is away."""
        return store.put_skills(self.index()) if self.root.is_dir() else []

    def view(self, name: str, file_path: str = "") -> dict[str, Any]:
        """Read ``SKILL.md`` with the list of other files, or one of those files."""
        folder = self._folder(name)
        target = self._file(folder, file_path)
        text = self._read(target)
        if text is None:
            raise ValueError(f"skill {name} has no file {file_path or SKILL_FILE}")
        self._seen[target] = text_digest(text)
        shown: dict[str, Any] = {"name": name, "file": file_path or SKILL_FILE, "folder": str(folder), "content": text}
        if target.name == SKILL_FILE and target.parent == folder:
            shown["files"] = sorted(path.relative_to(folder).as_posix() for part in FOLDERS for path in (folder / part).rglob("*")
                                    if path.is_file() and not path.name.startswith("."))
        return shown

    # -- changing --------------------------------------------------------------------------------------------

    def change(self, store: MemoryStore, action: str, name: str, source: Source, fields: Mapping[str, Any]) -> dict[str, Any]:
        """Carry out one ``skill_manage`` action. Raises ``ValueError`` with what to do instead when it is refused."""
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        with file_lock(store.state / ".skills.lock"):
            if action == "create":
                if not _NAME.fullmatch(name):
                    raise MemoryRefused("skill_name", "a skill name has lower-case letters, digits, hyphens, dots and underscores, at most 64")
                if (self.root / name).exists():
                    raise MemoryRefused("skill_exists", f"skill {name} exists; view it and patch it instead", name=name)
                self._write(store, self.root / name / SKILL_FILE, _needed(fields, "content"), action, source, new=True)
            elif action == "delete":
                self._delete(store, self._folder(name), source)
            else:
                self._edit(store, self._folder(name), action, source, fields)
            self.sync(store)
        return {"name": name, "action": action, "file": str(fields.get("file_path") or SKILL_FILE)}

    def _edit(self, store: MemoryStore, folder: Path, action: str, source: Source, fields: Mapping[str, Any]) -> None:
        file_path = str(fields.get("file_path") or "")
        target = self._file(folder, file_path)
        if action != "patch" and target.parent == folder:
            raise ValueError(f"{action} is for files below {', '.join(FOLDERS)}; change {SKILL_FILE} with patch")
        present = self._read(target)
        if action == "remove_file":
            if present is None:
                raise ValueError(f"there is no file {file_path}")
            self._require_view(folder, target, present)
            target.unlink()
            store.log_file(action, _target(self.root, target), present, None, source)
        elif action == "write_file":
            self._write(store, target, _needed(fields, "file_content"), action, source, new=present is None)
        elif present is None:
            raise ValueError(f"there is no file {file_path or SKILL_FILE} to patch")
        elif fields.get("content") is not None:
            self._write(store, target, str(fields["content"]), action, source)
        else:
            self._require_view(folder, target, present)
            old, new = _needed(fields, "old_string"), str(fields.get("new_string") or "")
            count = present.count(old)
            if count == 0 or (count > 1 and not fields.get("replace_all")):
                raise ValueError(f"old_string occurs {count} times; " + ("copy it from skill_view" if not count else "add context or set replace_all"))
            self._write(store, target, present.replace(old, new), action, source)

    def _write(self, store: MemoryStore, target: Path, text: str, action: str, source: Source, *, new: bool = False) -> None:
        folder = self.root / target.relative_to(self.root).parts[0]
        present = None if new else self._read(target)
        if present is not None:
            self._require_view(folder, target, present)
        refuse_private(text)
        if target.parent == folder:
            if len(text) > _TEXT_LIMIT:
                raise ValueError(f"{SKILL_FILE} has {len(text)} characters, the limit is {_TEXT_LIMIT}; move depth into references/")
            _parse(text)
        elif len(text.encode()) > _FILE_LIMIT:
            raise ValueError("a supporting file may have at most 1 MiB")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target, text.encode(), already_locked=True)
        self._seen[target] = text_digest(text)
        store.log_file(action, _target(self.root, target), present, text, source)

    def _delete(self, store: MemoryStore, folder: Path, source: Source) -> None:
        self._require_view(folder, folder / SKILL_FILE, self._read(folder / SKILL_FILE) or "")
        store.log_file("delete", f"skill:{folder.name}/", self._put_away(folder), None, source)

    def _put_away(self, folder: Path) -> str:
        kept = self.root / ARCHIVE / f"{folder.name}-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000:03d}"
        kept.parent.mkdir(parents=True, exist_ok=True)
        folder.rename(kept)
        return kept.name

    def rollback(self, store: MemoryStore, name: str, source: Source) -> dict[str, Any]:
        """Undo the latest change of a skill's files; calling it again steps further back."""
        if not _NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not a skill name")
        folder = self.root / name
        with file_lock(store.state / ".skills.lock"):
            row = store.last_file_change(f"skill:{name}/")
            if row is None:
                raise MemoryRefused("undo_none", f"there is no change of skill {name} left to undo")
            file_path = row["target"].removeprefix(f"skill:{name}/")
            if row["action"] == "delete":
                if folder.exists():
                    raise ValueError(f"skill {name} exists again; the deleted one is kept in {self.root / ARCHIVE / row['before']}")
                (self.root / ARCHIVE / row["before"]).rename(folder)
            else:
                target = self._file(folder, "" if file_path == SKILL_FILE else file_path)
                if self._read(target) != row["after"]:
                    raise MemoryRefused("undo_outside", f"{file_path} was edited outside memory since; change it with skill_manage instead", file=file_path)
                if row["before"] is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    write_file_locked(target, row["before"].encode(), already_locked=True)
                elif target == folder / SKILL_FILE:
                    self._put_away(folder)
                else:
                    target.unlink()
                self._seen.pop(target, None)
            store.mark_undone(row["change"])
            store.log_file("rollback", row["target"], row["after"], row["before"], source, undone=True)
            self.sync(store)
        return {"name": name, "undone": row["action"], "file": file_path or SKILL_FILE}

    # -- files -----------------------------------------------------------------------------------------------

    def _folder(self, name: str) -> Path:
        folder = self.root / name
        if not _NAME.fullmatch(name) or not (folder / SKILL_FILE).is_file():
            raise ValueError(f"there is no skill {name!r}; skills_list shows them")
        return folder

    def _file(self, folder: Path, file_path: str) -> Path:
        """A file inside the skill. Anything that would lead out of the skill, also through a link, is refused."""
        if not file_path or file_path == SKILL_FILE:
            return folder / SKILL_FILE
        parts = PurePosixPath(file_path).parts
        if len(parts) < 2 or parts[0] not in FOLDERS or any(part in ("..", ".") or part.startswith(".") for part in parts):
            raise ValueError(f"file_path is relative to the skill and starts with {', '.join(f'{part}/' for part in FOLDERS)}")
        target = folder.joinpath(*parts)
        if not target.resolve().is_relative_to(self.root.resolve() / folder.name):
            raise ValueError(f"{file_path} leads out of the skill")
        return target

    @staticmethod
    def _read(target: Path) -> str | None:
        if not target.is_file():
            return None
        ensure_local(target, timeout=10.0)
        try:
            return target.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{target.name} is not a text file") from exc

    def _require_view(self, folder: Path, target: Path, present: str) -> None:
        """Refuse to change text that this session has not seen as it is now."""
        if self._seen.get(target) != text_digest(present):
            shown = "" if target.parent == folder else f", file_path={target.relative_to(folder).as_posix()!r}"
            raise ValueError(f"read it first: call skill_view(name={folder.name!r}{shown}) and base the change on what it returns")


def _parse(text: str) -> tuple[str, tuple[str, ...]]:
    """Description and scopes from the frontmatter of a ``SKILL.md``; raises ``ValueError`` when it is not usable."""
    match = _FRONTMATTER.fullmatch(text)
    if match is None:
        raise MemoryRefused("skill_format", f"{SKILL_FILE} starts with a frontmatter block between two lines of ---")
    try:
        head = yaml.safe_load(match[1])
    except yaml.YAMLError as exc:
        raise MemoryRefused("skill_format", f"the frontmatter of {SKILL_FILE} is not valid YAML: {exc}") from exc
    if not isinstance(head, dict) or not head.get("name") or not head.get("description"):
        raise MemoryRefused("skill_format", "the frontmatter needs name and description")
    if not match[2].strip():
        raise MemoryRefused("skill_format", f"{SKILL_FILE} needs instructions after the frontmatter")
    description = " ".join(str(head["description"]).split())
    if len(description) > _DESCRIPTION_LIMIT:
        raise ValueError(f"the description has {len(description)} characters, the limit is {_DESCRIPTION_LIMIT}")
    scopes = head.get("scopes") or ()
    if isinstance(scopes, str) or not isinstance(scopes, Sequence):
        raise ValueError("scopes is a list such as [task_kind:figure]")
    return description, tuple(str(scope) for scope in scopes)


def _needed(fields: Mapping[str, Any], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} is needed for this action")
    return value


def _target(root: Path, file: Path) -> str:
    return f"skill:{file.relative_to(root).as_posix()}"


def text_digest(text: str) -> str:
    """Fingerprint of a file's text, by which a view and a later change are matched."""
    return hashlib.sha256(text.encode()).hexdigest()
