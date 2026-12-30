"""Skills of personal memory: folders with a ``SKILL.md`` that say how to do one class of work.

The files are the originals and may be edited by hand; the store only keeps their names, descriptions and the scopes
that call for them. Every write through this module needs a current view of the file it changes, and keeps the old text.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from mpcore.fs import ensure_local, file_lock, stat_passive, write_file_locked

from .memory_store import MemoryChanged, MemoryRefused, MemoryStore, Source, refuse_private

SKILL_FILE = "SKILL.md"
FOLDERS = ("references", "templates", "scripts", "assets")
ARCHIVE = ".archive"
ACTIONS = ("create", "patch", "write_file", "remove_file", "delete")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_HANDLE = re.compile(r"(?P<name>[a-z0-9][a-z0-9._-]{0,63})-(?P<day>[0-9]{8})-(?P<clock>[0-9]{6})-(?:[0-9]{3}|[a-f0-9]{32})")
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
            found[folder.name] = self._metadata(file) if _NAME.fullmatch(folder.name) and not folder.is_symlink() else None
        return found

    @staticmethod
    def _metadata(file: Path) -> tuple[str, tuple[str, ...]] | None:
        try:
            if stat_passive(file).status == "ok" and not file.is_symlink():
                return _parse(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return None

    def sync(self, store: MemoryStore) -> list[str]:
        """Bring the store's list of skills up to date under the same lock as file mutations."""
        with file_lock(store.state / ".skills.lock"):
            return self._sync(store)

    def _sync(self, store: MemoryStore) -> list[str]:
        return store.put_skills(self.index()) if self.root.is_dir() else []

    def cards(self, store: MemoryStore) -> tuple[dict[str, str], list[dict[str, Any]]]:
        """Active skill versions and all archived handles, independent of the recent changes list."""
        with file_lock(store.state / ".skills.lock"):
            self._sync(store)
            live = {}
            for row in store.db.read(lambda c: c.execute("SELECT title FROM nodes WHERE kind = 'skill' AND valid_until IS NULL").fetchall()):
                with suppress(ValueError, FileNotFoundError):
                    live[row[0]] = _folder_version(self._folder(row[0]))
            archived = []
            parent = self.root / ARCHIVE
            if parent.is_dir() and not parent.is_symlink():
                for folder in sorted(parent.iterdir(), reverse=True):
                    with suppress(ValueError, FileNotFoundError):
                        saved, name = self._archived(folder.name)
                        known = self._metadata(saved / SKILL_FILE)
                        archived.append({"handle": saved.name, "name": name, "description": known[0] if known else "",
                                         "updated": _archive_time(saved.name), "base": _folder_version(saved)})
            return live, archived

    def view(self, name: str, file_path: str = "") -> dict[str, Any]:
        """Read ``SKILL.md`` with the list of other files, or one of those files."""
        folder = self._folder(name)
        target = self._file(folder, file_path)
        text = self._read(target)
        if text is None:
            raise ValueError(f"skill {name} has no file {file_path or SKILL_FILE}")
        self._seen[target] = text_digest(text)
        shown: dict[str, Any] = {"name": name, "file": file_path or SKILL_FILE, "folder": str(folder), "content": text, "base": _file_version(folder, target, text)}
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
                if os.path.lexists(self.root / name):
                    raise MemoryRefused("skill_exists", f"skill {name} exists; view it and patch it instead", name=name)
                self._write(store, self.root / name / SKILL_FILE, _needed(fields, "content"), action, source, new=True)
            elif action == "delete":
                self._delete(store, self._folder(name), source)
            else:
                folder = self._folder(name)
                if "base" in fields:
                    file = str(fields.get("file_path") or "")
                    target = self._file(folder, file)
                    present = self._read(target)
                    if present is None or _file_version(folder, target, present) != fields["base"]:
                        raise MemoryChanged(f"{file or SKILL_FILE} of skill {name}")
                    self._seen[target] = text_digest(present)
                self._edit(store, folder, action, source, fields)
            self._sync(store)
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

    def retire(self, store: MemoryStore, name: str, *, base: str, source: Source) -> str:
        """Archive an active skill from its card version; return its exact archive handle."""
        with file_lock(store.state / ".skills.lock"):
            folder = self._checked_folder(name, "", base)
            return self._retire(store, folder, source)

    def restore(self, store: MemoryStore, handle: str, *, base: str, source: Source) -> str:
        """Restore exactly one archived skill; never overwrite an active skill with the same name."""
        with file_lock(store.state / ".skills.lock"):
            saved = self._checked_folder("", handle, base)
            return self._restore(store, saved, source)

    def purge(self, store: MemoryStore, name: str, *, handle: str = "", base: str) -> None:
        """Remove one exact active or archived generation and its file journal."""
        with file_lock(store.state / ".skills.lock"):
            folder = self._checked_folder(name, handle, base)
            original = _HANDLE.fullmatch(handle)["name"] if handle else name
            store.purge_skill(original, handle=handle, remove=lambda: shutil.rmtree(folder))

    def _checked_folder(self, name: str, handle: str, base: str) -> Path:
        try:
            folder = self._archived(handle)[0] if handle else self._folder(name)
            if _folder_version(folder) == base:
                return folder
        except (ValueError, FileNotFoundError):
            pass  # The target was moved, removed, or changed after the card was opened.
        raise MemoryChanged(handle or name)

    def _delete(self, store: MemoryStore, folder: Path, source: Source) -> None:
        self._require_view(folder, folder / SKILL_FILE, self._read(folder / SKILL_FILE) or "")
        self._retire(store, folder, source)

    def _retire(self, store: MemoryStore, folder: Path, source: Source, *, undo_create: str = "") -> str:
        parent = self.root / ARCHIVE
        parent.mkdir(exist_ok=True)
        if parent.is_symlink():
            raise MemoryRefused("skill_gone", "the archive is not a skill folder")
        saved = parent / f"{folder.name}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex}"
        folder.rename(saved)
        try:
            store.move_skill_history(folder.name, saved.name, archived=True, source=source, undo_create=undo_create)
        except Exception:
            saved.rename(folder)
            raise
        return saved.name

    def _restore(self, store: MemoryStore, saved: Path, source: Source) -> str:
        name = _HANDLE.fullmatch(saved.name)["name"]
        folder = self.root / name
        if os.path.lexists(folder):
            raise MemoryRefused("skill_restore_conflict", f"an active skill named {name} already exists", name=name)
        saved.rename(folder)
        try:
            store.move_skill_history(name, saved.name, archived=False, source=source)
        except Exception:
            folder.rename(saved)
            raise
        self._sync(store)
        return name

    def rollback(self, store: MemoryStore, name: str, source: Source, *, change_id: int | None = None) -> dict[str, Any]:
        """Undo the latest skill change, refusing a supplied change ID that is no longer current."""
        if not _NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not a skill name")
        folder = self.root / name
        with file_lock(store.state / ".skills.lock"):
            row = store.last_file_change(f"skill:{name}/", active=os.path.lexists(folder))
            if change_id is not None and (row is None or row["id"] != change_id):
                raise MemoryChanged(name)
            if row is None:
                raise MemoryRefused("undo_none", f"there is no change of skill {name} left to undo")
            file_path = row["target"].removeprefix(f"skill:{name}/")
            if row["action"] == "delete":
                self._restore(store, self._archived(row["archive"])[0], source)
            else:
                target = self._file(self._folder(name), file_path)
                if self._read(target) != row["after"]:
                    raise MemoryRefused("undo_outside", f"{file_path} was edited outside memory since; change it with skill_manage instead", file=file_path)
                if row["before"] is None and target == folder / SKILL_FILE:
                    self._retire(store, folder, source, undo_create=row["change"])
                else:
                    if row["before"] is not None:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        write_file_locked(target, row["before"].encode(), already_locked=True)
                    else:
                        target.unlink()
                    store.mark_undone(row["change"])
                    store.log_file("rollback", row["target"], row["after"], row["before"], source, undone=True)
                    self._sync(store)
                self._seen.pop(target, None)
        return {"name": name, "undone": row["action"], "file": file_path or SKILL_FILE}

    # -- files -----------------------------------------------------------------------------------------------

    def _folder(self, name: str) -> Path:
        folder = self.root / name
        if not _NAME.fullmatch(name) or not _is_skill(folder):
            raise MemoryRefused("skill_gone", f"there is no skill {name!r}; skills_list shows them")
        return folder

    def _archived(self, handle: str) -> tuple[Path, str]:
        match = _HANDLE.fullmatch(handle)
        parent = self.root / ARCHIVE
        folder = parent / handle
        if not match or parent.is_symlink() or not _is_skill(folder):
            raise MemoryRefused("skill_gone", "there is no archived skill with that handle")
        return folder, match["name"]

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


def _is_skill(folder: Path) -> bool:
    return not folder.is_symlink() and not (folder / SKILL_FILE).is_symlink() and (folder / SKILL_FILE).is_file()


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    st = path.lstat()
    return st.st_dev, st.st_ino, st.st_mode, st.st_mtime_ns, st.st_ctime_ns


def _file_version(folder: Path, file: Path, text: str) -> str:
    return text_digest(f"{_identity(folder)}:{_identity(file)}:{text}")


def _folder_version(folder: Path) -> str:
    # Metadata only: don't hydrate archived files in iCloud to render their cards.
    def fail(exc: OSError) -> None:
        raise exc

    entries = [(folder.name, _identity(folder))]
    for root, dirs, files in folder.walk(on_error=fail):
        for name in dirs + files:
            path = root / name
            entries.append((path.relative_to(folder).as_posix(), _identity(path)))
    return text_digest(repr(sorted(entries)))


def _archive_time(handle: str) -> int:
    parts = _HANDLE.fullmatch(handle)
    return int(time.mktime(time.strptime(parts["day"] + parts["clock"], "%Y%m%d%H%M%S")) * 1000)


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
