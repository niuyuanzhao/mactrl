"""Managed stdio MCP server ``memory``: entries, skills and past conversations, from any project."""

from __future__ import annotations

import functools
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mpcore.paths import plugin_state_dir
from mptranscripts.sessions import SessionLocator
from mptranscripts.store import TranscriptStore

from .memory_hooks import SKILLS_DIR, memory_folder, undo
from .memory_review import REVIEW_ENV
from .memory_skills import SkillLibrary
from .memory_store import Anchors, MemoryNotReady, MemoryStore, Source, state_folder
from .settings import config_dir

SERVER_NAME: Final = "memory"
INSTRUCTIONS: Final = (
    "The user's personal memory across all projects: entries with the scopes they hold in, skills that say how to do a class "
    "of work, and past conversations. Save what the user settles as soon as it is said; look here before asking again."
)
BACKFILL_SECONDS: Final = 5.0
_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def _explained(tool: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Answer with the reason instead of raising: the SDK hides exception text from the model."""

    @functools.wraps(tool)
    def answer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return {"ok": True, **tool(*args, **kwargs)}
        except (MemoryNotReady, ValueError, OSError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}

    return answer


def open_transcripts() -> TranscriptStore | None:
    """The workspace's index of session files, or None on a machine that has none."""
    index = plugin_state_dir("workspace") / "transcripts.sqlite3"
    assets = index.parent / "transcript-assets"
    if not index.is_file() or not assets.is_dir():
        return None
    return TranscriptStore(index, assets.resolve(), locator=SessionLocator(config_dir() / "projects"))


def create_memory_mcp_server(
    state: Path, directory: str | Path, source: Source, *, transcripts: Callable[[], TranscriptStore | None] = open_transcripts,
) -> MCPServer:
    """Create the server for one session. The store is opened for each call; only what skills were viewed is remembered."""
    server = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)
    anchors = Anchors.of(directory, state)
    libraries: dict[Path, SkillLibrary] = {}
    opened: list[TranscriptStore] = []

    def library(store: MemoryStore) -> SkillLibrary:
        folder = memory_folder(store)
        if folder is None:
            raise ValueError("no skill folder is configured")
        return libraries.setdefault(folder, SkillLibrary(folder / SKILLS_DIR))

    def memory_explore(query: str = "", scope: str = "", limit: int = 15) -> dict[str, Any]:
        """Search all entries by words, or open one scope or entry by its id for everything known about it.

        Without arguments it lists the scopes. `scope` takes an id such as "project:current" or "mem:…".
        """
        with MemoryStore(state) as store:
            return store.explore(anchors, query, scope, limit=limit)

    def memory_save(
        title: str, summary: str, requires: list[str], kind: Literal["rule", "fact"] = "rule", body: str = "",
        excepts: list[str] | None = None, cues: list[str] | None = None, aliases: dict[str, list[str]] | None = None,
        context: list[list[str]] | None = None, entry: str = "", supersedes: str = "", quote: str = "", pinned: bool | None = None,
    ) -> dict[str, Any]:
        """Remember one rule or fact, with the scopes it holds in. `summary` says what to do, in one or two sentences.

        `requires`: every scope that must apply, e.g. ["user:owner"], ["project:current"], ["machine:current"],
        ["task_kind:figure"] or ["audience:students", "task_kind:cli"]. `cues`: scopes that make it worth showing.
        `excepts`: scopes where it does not hold. `aliases`: other names of a scope, {"audience:students": ["学生"]}.
        `context`: scope pairs where the first brings the second, [["project:current", "audience:students"]].
        `entry`: id of an entry to replace in place. `supersedes`: id of an older entry this one ends.
        `body`: detail that is only read on demand. `quote`: the user's own words. `pinned`: only when the user asks
        for it to be shown always. The answer names similar entries; replace one of them if it says the same.
        """
        with MemoryStore(state) as store:
            return store.save(anchors, title=title, summary=summary, requires=requires, kind=kind, body=body, excepts=excepts or (),
                              cues=cues or (), aliases=aliases, context=context or (), entry=entry, supersedes=supersedes, pinned=pinned,
                              source=Source(source.actor, source.session, quote))

    def memory_except(entry: str, scope: str) -> dict[str, Any]:
        """State where an entry does not hold, e.g. scope="project:current". It stays in force everywhere else."""
        with MemoryStore(state) as store:
            return store.add_exception(anchors, entry, scope, source=source)

    def memory_retire(entry: str) -> dict[str, Any]:
        """End an entry that no longer holds anywhere. It can be brought back with memory_rollback."""
        with MemoryStore(state) as store:
            return store.retire(entry, source=source)

    def memory_rollback(target: str) -> dict[str, Any]:
        """Undo the latest change of an entry ("mem:…") or of a skill ("skill:<name>"). Repeat it to go further back."""
        with MemoryStore(state) as store:
            return undo(store, library(store) if target.startswith("skill:") else None, target, source)

    def skills_list() -> dict[str, Any]:
        """List available skills (name + description). Use skill_view(name) to load full content."""
        with MemoryStore(state) as store:
            found = library(store).index()
        unreadable = [name for name, known in found.items() if known is None]
        return {"skills": [{"name": name, "description": known[0]} for name, known in found.items() if known is not None],
                **({"unreadable": unreadable} if unreadable else {})}

    def skill_view(name: str, file_path: str = "") -> dict[str, Any]:
        """Load a skill's SKILL.md, or one of its linked references, templates or scripts.

        The first call returns SKILL.md plus the list of its files; call again with file_path to read one.
        """
        with MemoryStore(state) as store:
            return library(store).view(name, file_path)

    def skill_manage(
        action: Literal["create", "patch", "write_file", "remove_file", "delete"], name: str, content: str | None = None,
        old_string: str | None = None, new_string: str | None = None, replace_all: bool = False, file_path: str = "",
        file_content: str | None = None,
    ) -> dict[str, Any]:
        """Create, update or delete skills: your procedural memory for recurring tasks.

        create: `content` is the full SKILL.md, YAML frontmatter (name, description, optional scopes) and markdown body.
        patch: replace `old_string` with `new_string` (preferred), or give `content` for a full rewrite; `file_path`
        names a supporting file instead of SKILL.md. write_file / remove_file: a supporting file, `file_path` starting
        references/, templates/, scripts/ or assets/. delete: only when the user asks. View a file before changing it.
        Description: 'Use when <trigger>. <behavior>.' Write lessons, not logs: imperative rule + why, no dates or
        incident narration, one rule per lesson, references/ named by topic (extend before adding).
        """
        fields = {"content": content, "old_string": old_string, "new_string": new_string, "replace_all": replace_all,
                  "file_path": file_path, "file_content": file_content}
        with MemoryStore(state) as store:
            return library(store).change(store, action, name, source, fields)

    def session_search(query: str = "", session: str = "", position: int = 0, everyone: bool = False, project: str = "", limit: int = 10) -> dict[str, Any]:
        """Search past conversations of every project, newest first, or read on around a hit.

        `query`: words that must all occur; only the user's own messages unless `everyone` is true. To read around a hit,
        pass its `session` and `position` without a query. `project` narrows to one project folder name.
        """
        if not opened and (found := transcripts()) is not None:
            opened.append(found)
        if not opened:
            raise ValueError("there is no index of past conversations on this machine")
        index, limit = opened[0], max(1, min(limit, 30))
        if session and not query:
            turns = index.get_turns(session, offset=max(0, position - 2), limit=limit)
            return {"session": session, "turns": [{"position": max(0, position - 2) + at, "role": turn.role, "text": turn.text[:4000]}
                                                  for at, turn in enumerate(turns)]}
        if not query.strip():
            raise ValueError("give a query, or a session with a position")
        progress = index.backfill_index(max_seconds=BACKFILL_SECONDS)
        hits = index.search_messages(query, limit=limit, project=project or None, own_only=not everyone)
        return {"hits": [{"session": hit.session_id, "position": hit.position, "project": hit.project, "time": hit.timestamp,
                          "role": hit.role, "text": hit.snippet} for hit in hits],
                **({"note": f"{progress['pending']} session files are not indexed yet; search again to go on"} if progress["pending"] else {})}

    for tool, notes in ((memory_explore, _READ), (memory_save, _WRITE), (memory_except, _WRITE), (memory_retire, _WRITE),
                        (memory_rollback, _WRITE), (skills_list, _READ), (skill_view, _READ), (skill_manage, _WRITE), (session_search, _READ)):
        # Some routes do not expose ToolSearch. Eagerly declare memory without changing other servers' deferral.
        server.add_tool(_explained(tool), name=tool.__name__, description=(tool.__doc__ or "").strip(), annotations=notes,
                        meta={"anthropic/alwaysLoad": True})
    return server


def main() -> int:
    """Entry point of the managed ``mpclaude-memory-mcp`` stdio server."""
    reviewed = os.environ.get(REVIEW_ENV) or ""
    source = Source("review", reviewed) if reviewed else Source("agent", os.environ.get("CLAUDE_CODE_SESSION_ID") or "")
    create_memory_mcp_server(state_folder(), os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd(), source).run("stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
