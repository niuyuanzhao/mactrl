"""Care of the memory store: the copy in the synchronized folder, the readable export, and the daily tidy-up.

The live database never lies in a synchronized folder, where its companion files would be uploaded one by one. A whole
copy goes there instead. It carries the identity of its store and a generation number, so a new, older or damaged store
never replaces a good copy, and a machine without a store starts from the copy.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from mpcore.fs import ensure_local, file_lock, write_file_locked

from .memory_store import DB_NAME, OWNER, TOPICS, Change, MemoryStore, Source, now_ms
from .memory_text import terms

HEALTH_NAME = "health.json"  # read by the workspace alert center
EXPORT_DIR = "export"
TIDY_INTERVAL_MS = 20 * 60 * 60 * 1000
DAY_MS = 24 * 60 * 60 * 1000
STALE_DAYS, ARCHIVE_DAYS, SESSION_DAYS = 90, 180, 30
_EXPORT_HEAD = "<!-- 由记忆库自动生成。改这个文件不会生效；要改哪一条，告诉 Claude 或用 mpclaude-memory。 -->"
_TYPE_TITLES = {"user": "所有项目", "project": "项目", "machine": "机器", "audience": "对象", "task_kind": "工作类型", "tool": "工具", "domain": "领域"}


class MemoryConflict(RuntimeError):
    """The synchronized copy does not descend from this store, so neither may replace the other."""


# -- copy and restore ----------------------------------------------------------------------------------------


def copy_due(store: MemoryStore) -> bool:
    """Whether something changed since the last copy."""
    return store.last_change() > int(store.meta("copied_change") or 0)


def back_up(store: MemoryStore, folder: Path, *, force: bool = False) -> bool:
    """Copy the store into the synchronized folder when something changed since the last copy; return whether it did.

    Raises ``MemoryConflict`` when the copy there is newer or belongs to another store, and ``OSError``, ``ValueError``
    or ``sqlite3.Error`` when it cannot be read or written. Every outcome is recorded for the alert center.
    """
    with file_lock(store.state / ".copy.lock"):
        if not force and not copy_due(store):
            return False
        newest = store.last_change()
        try:
            _write_copy(store, folder / DB_NAME)
        except MemoryConflict:
            _report(store, copy_blocked=True)
            raise
        except (OSError, ValueError, sqlite3.Error):
            _report(store, copy_failures=health(store)["copy_failures"] + 1)
            raise
        store.set_meta(copied_change=str(newest))
        _report(store, copy_blocked=False, copy_failures=0)
        return True


def _write_copy(store: MemoryStore, target: Path) -> None:
    present, generation = _read_copy(target), int(store.meta("generation") or 0)
    if present is not None:
        identity, copied = lineage(present)
        if identity != store.meta("store_id") or copied > generation:
            raise MemoryConflict(f"{target} belongs to another or a newer memory store; it was left alone")
    staging = store.state / f".{DB_NAME}.copy"
    staging.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(staging)) as copy:
            store.db.read(lambda c: c.backup(copy))
            copy.execute("INSERT INTO meta VALUES ('generation', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (str(generation + 1),))
            for table in ("session_scopes", "session_shown"):  # what this machine's sessions saw means nothing elsewhere
                copy.execute(f"DELETE FROM {table}")
            copy.commit()
            copy.execute("PRAGMA journal_mode = DELETE")
            copy.execute("VACUUM")
        body = staging.read_bytes()
        lineage(body)
        # The store learns the number first: a copy that then fails leaves a gap, never a copy that looks newer.
        store.set_meta(generation=str(generation + 1))
        target.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target, body, already_locked=True, file_mode=0o600)
    finally:
        staging.unlink(missing_ok=True)


def _read_copy(target: Path) -> bytes | None:
    if not target.is_file():
        return None
    ensure_local(target, timeout=10.0)
    return target.read_bytes()


def lineage(body: bytes) -> tuple[str, int]:
    """Identity and generation of a copied store. Raises ``ValueError`` when the copy is damaged or is not one."""
    with closing(sqlite3.connect(":memory:")) as probe:
        try:
            probe.deserialize(body)
            sound = probe.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            meta = dict(probe.execute("SELECT key, value FROM meta WHERE key IN ('store_id', 'generation')")) if sound else {}
        except sqlite3.DatabaseError as exc:
            raise ValueError("the memory copy is damaged") from exc
    if "store_id" not in meta:
        raise ValueError("the memory copy is damaged")
    return meta["store_id"], int(meta.get("generation", 0))


def settle(store: MemoryStore, folder: Path, *, keep: str) -> None:
    """End a conflict by hand: ``keep`` the store of this computer (``local``) or the copy (``copy``).

    Nothing is lost: the one that is not kept is set aside under a dated name in the same folder. ``store`` is closed
    when the copy takes its place.
    """
    target, stamp = folder / DB_NAME, time.strftime("%Y%m%d-%H%M%S")
    if keep == "local":
        if target.is_file():
            target.rename(target.with_name(f"set-aside-{stamp}.sqlite3"))
        back_up(store, folder, force=True)
        return
    if keep != "copy":
        raise ValueError("keep is local or copy")
    body = _read_copy(target)
    if body is None:
        raise ValueError(f"there is no copy in {folder}")
    lineage(body)
    with file_lock(store.state / ".copy.lock"):
        store.db.read(lambda c: c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall())
        store.close()
        local = store.path
        local.rename(local.with_name(f"set-aside-{stamp}.sqlite3"))
        for suffix in ("-wal", "-shm"):
            local.with_name(local.name + suffix).unlink(missing_ok=True)
        write_file_locked(local, body, already_locked=True, file_mode=0o600)
    with MemoryStore(store.state) as taken:
        taken.set_meta(folder=str(folder), copied_change=str(taken.last_change()))
        _report(taken, copy_blocked=False, copy_failures=0)


def restore(state: Path, folder: Path) -> bool:
    """Start a missing or never used local store from the synchronized copy; return whether there was one.

    Raises ``OSError`` when the copy cannot be read now and ``ValueError`` when it is damaged. The caller must stop
    then: going on would start a second, empty memory beside the real one.
    """
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    local, source = state / DB_NAME, folder / DB_NAME
    with file_lock(state / ".copy.lock"):
        if local.exists():
            with MemoryStore(state) as present:
                if present.last_change():
                    return False
        try:
            ensure_local(source, timeout=60.0)
            body = source.read_bytes()
        except FileNotFoundError:
            return False
        lineage(body)
        for suffix in ("-wal", "-shm", "-journal"):
            local.with_name(local.name + suffix).unlink(missing_ok=True)
        write_file_locked(local, body, already_locked=True, file_mode=0o600)
        return True


def health(store: MemoryStore) -> dict[str, Any]:
    """The last reported state; a missing or unreadable report counts as healthy."""
    try:
        found = json.loads((store.state / HEALTH_NAME).read_text(encoding="utf-8"))
        return {"copy_failures": int(found["copy_failures"]), "copy_blocked": bool(found["copy_blocked"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {"copy_failures": 0, "copy_blocked": False}


def _report(store: MemoryStore, **changed: Any) -> None:
    report = {**health(store), **changed}
    write_file_locked(store.state / HEALTH_NAME, json.dumps(report).encode(), file_mode=0o600)


# -- readable export -----------------------------------------------------------------------------------------


def export(store: MemoryStore, folder: Path) -> list[str]:
    """Write one Markdown page per scope plus ``INDEX.md``; return the names of the pages that changed.

    An entry stands on the page of its narrowest scope and links to the others. Pages of scopes that have nothing left
    are removed, and only pages that carry the generated-file line are ever removed.
    """
    pages = store.db.read(_pages)
    target = folder / EXPORT_DIR
    target.mkdir(parents=True, exist_ok=True)
    changed = []
    with file_lock(store.state / ".export.lock"):  # the lock stays out of the synchronized folder
        for name, text in pages.items():
            path, body = target / name, text.encode()
            if not path.is_file() or path.read_bytes() != body:
                write_file_locked(path, body, already_locked=True)
                changed.append(name)
        for path in target.glob("*.md"):
            if path.name not in pages and path.read_text(encoding="utf-8", errors="replace").startswith(_EXPORT_HEAD):
                path.unlink()
                changed.append(path.name)
    return sorted(changed)


def _pages(conn: sqlite3.Connection) -> dict[str, str]:
    scopes = {row["id"]: row for row in conn.execute("SELECT * FROM nodes WHERE kind = 'scope' AND valid_until IS NULL")}
    sections: dict[str, list[str]] = {}
    for row in conn.execute("SELECT * FROM nodes WHERE kind IN ('fact', 'rule') AND valid_until IS NULL ORDER BY pinned DESC, updated_ms DESC").fetchall():
        links: dict[str, list[str]] = {}
        for rel, dst in conn.execute("SELECT rel, dst FROM edges WHERE src = ? ORDER BY dst", (row["id"],)):
            links.setdefault(rel, []).append(dst)
        home = min(links.get("REQUIRES", [OWNER]), key=_narrowness)
        sections.setdefault(home, []).append(_section(row, links, home))
    lines = [_EXPORT_HEAD, "# 个人记忆", ""]
    for scope in sorted(sections, key=lambda item: (tuple(_TYPE_TITLES).index(item.partition(":")[0]), item)):
        kind = scope.partition(":")[0]
        lines.append(f"- {_TYPE_TITLES[kind]}：[[{_page(scope)[:-3]}|{scopes[scope]['title'] if scope in scopes else scope}]]（{len(sections[scope])} 条）")
    pages = {"INDEX.md": "\n".join(lines) + "\n"}
    for scope, parts in sections.items():
        title = scopes[scope]["title"] if scope in scopes else scope
        pages[_page(scope)] = "\n".join([_EXPORT_HEAD, f"# {_TYPE_TITLES[scope.partition(':')[0]]}：{title}", "", *parts])
    return pages


def _section(row: Mapping[str, Any], links: Mapping[str, list[str]], home: str) -> str:
    also = [scope for scope in links.get("REQUIRES", ()) if scope != home]
    notes = [f"还要求 {_wiki(also)}"] if also else []
    notes += [f"不适用于 {_wiki(links['EXCEPT'])}"] if "EXCEPT" in links else []
    notes += {"stale": ["很久没用到"], "archived": ["已归档，只在搜索时出现"]}.get(row["state"], [])
    day = time.strftime("%Y-%m-%d", time.localtime(row["updated_ms"] / 1000))
    lines = [f"## {row['title']}", "", row["summary"], ""]
    if row["body"]:
        lines += [row["body"], ""]
    return "\n".join([*lines, f"`{row['id']}` · {day}" + "".join(f" · {note}" for note in notes), "", ""])


def _narrowness(scope: str) -> int:
    return ("project", "audience", "machine", "tool", "task_kind", "domain", "user").index(scope.partition(":")[0])


def _page(scope: str) -> str:
    return "global.md" if scope == OWNER else scope.replace(":", "-", 1) + ".md"


def _wiki(scopes: Iterable[str]) -> str:
    return "、".join(f"[[{_page(scope)[:-3]}]]" for scope in scopes)


# -- tidying -------------------------------------------------------------------------------------------------


def tidy_due(store: MemoryStore) -> bool:
    """Whether the last tidy-up is about a day old."""
    return now_ms() - int(store.meta("tidied_ms") or 0) >= TIDY_INTERVAL_MS


def tidy(store: MemoryStore) -> dict[str, Any]:
    """Widen rules that several projects share, age entries nobody was shown, and forget old session records."""
    store.set_meta(tidied_ms=str(now_ms()))
    return {"widened": store.db.transaction(_widen), "aged": store.db.transaction(_age), "sessions": store.db.transaction(_forget_sessions)}


def _age(conn: sqlite3.Connection) -> dict[str, int]:
    """Set each entry's state by how long its scopes were in use without it being shown.

    Time only passes while the scopes of an entry are in use, so a project left alone for a year finds everything as
    it was. Pinned entries never age. An archived entry is still found by a search, and opening it brings it back.
    """
    idle = ("(SELECT min(s.used_ms) FROM edges e JOIN nodes s ON s.id = e.dst WHERE e.src = nodes.id AND e.rel = 'REQUIRES') "
            "- max(nodes.used_ms, nodes.updated_ms)")
    counts = {}
    for state, condition in (("archived", f"{idle} >= {ARCHIVE_DAYS * DAY_MS}"),
                             ("stale", f"{idle} >= {STALE_DAYS * DAY_MS} AND {idle} < {ARCHIVE_DAYS * DAY_MS}"),
                             ("active", f"{idle} < {STALE_DAYS * DAY_MS} AND state = 'stale'")):
        counts[state] = conn.execute(
            f"UPDATE nodes SET state = ? WHERE kind IN ('fact', 'rule') AND valid_until IS NULL AND NOT pinned AND state != ? "
            f"AND NOT (state = 'archived' AND ? = 'stale') AND {condition}", (state, state, state)).rowcount
    return counts


def _forget_sessions(conn: sqlite3.Connection) -> int:
    old = [row[0] for row in conn.execute(
        "SELECT session FROM (SELECT session, at_ms FROM session_shown UNION ALL SELECT session, at_ms FROM session_scopes) "
        "GROUP BY session HAVING max(at_ms) < ?", (now_ms() - SESSION_DAYS * DAY_MS,))]
    for table in ("session_scopes", "session_shown"):
        conn.executemany(f"DELETE FROM {table} WHERE session = ?", [(session,) for session in old])
    return len(old)


def _widen(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Merge a rule that was saved for several projects into one for the scope those projects share.

    Two projects are enough when both entries name a common kind of work, tool, machine or audience. Without one the
    only common scope is the user, which would reach every project, so that takes three.
    """
    rows = []
    for row in conn.execute("SELECT * FROM nodes WHERE kind = 'rule' AND valid_until IS NULL AND NOT pinned ORDER BY updated_ms DESC").fetchall():
        links: dict[str, set[str]] = {"REQUIRES": set(), "CUE": set(), "EXCEPT": set()}
        for rel, dst in conn.execute("SELECT rel, dst FROM edges WHERE src = ?", (row["id"],)):
            links.setdefault(rel, set()).add(dst)
        projects = {scope for scope in links["REQUIRES"] if scope.startswith("project:")}
        if len(projects) == 1:
            others = (links["REQUIRES"] - projects) | {scope for scope in links["CUE"] if scope.partition(":")[0] in TOPICS}
            rows.append((row, projects.pop(), others - {OWNER}, links["EXCEPT"]))
    widened, taken = [], set()
    for at, (row, project, others, excepts) in enumerate(rows):
        if row["id"] in taken:
            continue
        group = [(row, project, others, excepts)]
        group += [other for other in rows[at + 1:] if other[0]["id"] not in taken and other[1] not in {member[1] for member in group}
                  and _same_rule(row, other[0])]
        common = set.intersection(*(member[2] for member in group))
        if len(group) < (2 if common else 3):
            continue
        change = Change(conn, "widen", Source("tidy"))
        for member in group:
            taken.add(member[0]["id"])
            change.touch(member[0]["id"])
        now, requires = now_ms(), sorted(common) or [OWNER]
        conn.executemany("UPDATE nodes SET valid_until = ?, updated_ms = ? WHERE id = ?", [(now, now, member[0]["id"]) for member in group[1:]])
        conn.execute("UPDATE nodes SET reinforced = reinforced + ?, updated_ms = ? WHERE id = ?", (len(group) - 1, now, row["id"]))
        conn.execute("DELETE FROM edges WHERE src = ? AND rel IN ('REQUIRES', 'CUE')", (row["id"],))
        conn.executemany("INSERT OR IGNORE INTO edges (src, rel, dst) VALUES (?, ?, ?)", [
            *((row["id"], "REQUIRES", scope) for scope in requires),
            *((row["id"], "EXCEPT", scope) for scope in set().union(*(member[3] for member in group)) - set(requires)),
            *((row["id"], "SUPERSEDES", member[0]["id"]) for member in group[1:])])
        change.finish()
        widened.append({"id": row["id"], "title": row["title"], "requires": requires, "projects": sorted(member[1] for member in group)})
    return widened


def _same_rule(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether two entries say the same: nearly equal titles, and summaries that share most of their terms and every number."""
    titles, summaries = ((terms(one[name]), terms(other[name])) for name in ("title", "summary"))
    return _overlap(*titles) >= 0.75 and _overlap(*summaries) >= 0.5 and _numbers(one) == _numbers(other)


def _overlap(one: set[str], other: set[str]) -> float:
    return len(one & other) / len(one | other) if one and other else 0.0


def _numbers(row: Mapping[str, Any]) -> list[str]:
    digits: Callable[[str], str] = lambda char: char if char.isdigit() or char == "." else " "
    return sorted(part.strip(".") for part in "".join(map(digits, f"{row['title']} {row['summary']}")).split() if part.strip("."))
