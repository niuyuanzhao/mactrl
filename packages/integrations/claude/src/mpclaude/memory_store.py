"""Personal memory: a small graph in one local SQLite file, read without any model call.

Two sorts of node share a table. *Scopes* say where something holds: the user, a machine, a project, an audience, a
kind of task, a tool or a subject. *Entries* are what is remembered: facts, rules and pointers to skills. Edges
connect them:

- ``REQUIRES``: every one of these scopes must be active before the entry may be shown.
- ``EXCEPT``: the entry is hidden while this scope is active.
- ``CUE``: a hint that the entry is worth showing when this scope comes up; it never unlocks anything.
- ``CONTEXT``: this scope brings another one with it, such as a project made for one audience.
- ``SUPERSEDES``: the entry replaced an older one.

A session starts with the scopes that are certain: the user, this machine and this project. Later messages may add
more. A project, machine or audience is added only when the user names it; a kind of task, a tool or a subject may also
be recognized by its words, because a wrong guess there shows a rule of the user's own rather than another project's.

Every change keeps the values it replaced, so any of them can be undone. ``memory_sync`` copies and maintains the store.
Only ``setup`` creates one: a hook or tool that finds none does nothing.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpcore.paths import plugin_state_dir
from mpcore.process import run_argv
from mpcore.sqlite import Migration, SqliteStore

from .memory_text import GENERIC_FOLDERS, clean_names, mentions, needs_no_lookup, private_data, terms

STATE_ENV = "MPCLAUDE_MEMORY_STATE_DIR"
DB_NAME = "graph.sqlite3"
MACHINE_FILE = "machine"
OWNER = "user:owner"
RESTRICTIVE = ("project", "machine", "audience")
TOPICS = ("task_kind", "domain", "tool")
SCOPE_TYPES = ("user", *RESTRICTIVE, *TOPICS)
KINDS = ("fact", "rule")
TITLE_LIMIT, SUMMARY_LIMIT, BODY_LIMIT = 120, 600, 8000

START_ITEMS, START_CHARS, START_SKILL_CHARS = 24, 2600, 900
TURN_ITEMS, TURN_SKILLS, TURN_CHARS = 5, 2, 1600
TURN_SCORE = 0.45
TOPIC_WORDS = 0.45  # share of a message's weightiest terms that must fit a topic before it counts as raised
ENTRY_WORDS = 0.5  # the same for one entry that is in scope but was not shown yet
REPLY_TAIL = 400

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE nodes (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('scope', 'fact', 'rule', 'skill')),
  scope_type TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '',
  aliases TEXT NOT NULL DEFAULT '[]', source_session TEXT NOT NULL DEFAULT '', source_project TEXT NOT NULL DEFAULT '',
  source_quote TEXT NOT NULL DEFAULT '', pinned INTEGER NOT NULL DEFAULT 0, reinforced INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'stale', 'archived')),
  valid_from INTEGER NOT NULL, valid_until INTEGER, updated_ms INTEGER NOT NULL,
  used_ms INTEGER NOT NULL, hits INTEGER NOT NULL DEFAULT 0);
CREATE INDEX nodes_live ON nodes (kind, state) WHERE valid_until IS NULL;
CREATE TABLE edges (src TEXT NOT NULL REFERENCES nodes (id), rel TEXT NOT NULL
  CHECK (rel IN ('REQUIRES', 'EXCEPT', 'CUE', 'CONTEXT', 'SUPERSEDES')), dst TEXT NOT NULL REFERENCES nodes (id),
  PRIMARY KEY (src, rel, dst)) WITHOUT ROWID;
CREATE INDEX edges_into ON edges (dst, rel);
CREATE TABLE terms (term TEXT NOT NULL, node TEXT NOT NULL REFERENCES nodes (id), PRIMARY KEY (term, node)) WITHOUT ROWID;
CREATE INDEX terms_node ON terms (node);
CREATE TABLE history (id INTEGER PRIMARY KEY, change TEXT NOT NULL, at_ms INTEGER NOT NULL, actor TEXT NOT NULL,
  session TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL, before TEXT, after TEXT, undone INTEGER NOT NULL DEFAULT 0);
CREATE INDEX history_target ON history (target, id);
CREATE INDEX history_change ON history (change);
CREATE TABLE session_scopes (session TEXT NOT NULL, scope TEXT NOT NULL, at_ms INTEGER NOT NULL, PRIMARY KEY (session, scope)) WITHOUT ROWID;
CREATE TABLE session_shown (session TEXT NOT NULL, node TEXT NOT NULL, at_ms INTEGER NOT NULL, PRIMARY KEY (session, node)) WITHOUT ROWID;
"""
_MIGRATIONS = (
    Migration(1, "memory graph", _SCHEMA),
    Migration(2, "memory revisions and archived skill history", """
        INSERT INTO meta SELECT 'revision', max(coalesce(max(id), 0),
            coalesce((SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'copied_change'), 0)) FROM history;
        ALTER TABLE history ADD COLUMN archive TEXT NOT NULL DEFAULT '';
        -- The retired generation owns file history up to and including its archive operation.
        WITH retired AS MATERIALIZED (
          SELECT id, target, before AS handle FROM history
          WHERE action = 'delete' AND NOT undone AND target LIKE 'skill:%/' AND before IS NOT NULL
        ), archived AS MATERIALIZED (
          SELECT h.id, (SELECT r.handle FROM retired r
            WHERE r.id >= h.id AND r.target = substr(h.target, 1, instr(h.target, '/'))
            ORDER BY r.id LIMIT 1) AS handle
          FROM history h WHERE h.target LIKE 'skill:%/%'
        )
        UPDATE history AS h SET archive = a.handle FROM archived a WHERE a.id = h.id AND a.handle IS NOT NULL;
        -- Skill graph images are derived, not the journal of skill files. Old images have no generation.
        DELETE FROM history WHERE target LIKE 'skill:%' AND instr(target, '/') = 0;
        """),
)

# Names for common kinds of work, so that entries about the same work meet under one scope from the first day.
_STARTING_TOPICS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("figure", "画图", "Making or revising figures, plots, charts and diagrams.",
     ("figure", "figures", "plot", "plots", "matplotlib", "subfigure", "画图", "作图", "绘图", "重画", "画成", "画出", "张图", "个图", "线图", "点图", "柱状图", "热力图",
      "图表", "配图", "插图", "图注", "图例", "子图", "误差线")),
    ("writing", "写作", "Drafting, revising or proofreading papers, reports and other prose.",
     ("abstract", "manuscript", "proofread", "introduction section", "摘要", "引言", "改稿", "润色", "写作", "措辞", "正文")),
    ("cli", "命令行工具", "Building or changing command-line tools and small scripts.",
     ("cli", "command-line", "subcommand", "argparse", "命令行", "子命令", "小工具")),
    ("experiment", "实验", "Running experiments, benchmarks, ablations and sweeps and reporting results.",
     ("experiment", "experiments", "benchmark", "ablation", "multi-seed", "实验", "消融", "基准测试")),
    ("teaching", "教学材料", "Preparing exams, assignments, solutions and lecture material.",
     ("exam", "quiz", "homework", "syllabus", "answer key", "lecture slides", "考卷", "试卷", "出题", "作业题", "答案版", "课件")),
    ("ui", "界面", "Designing or changing web pages and application interfaces.",
     ("frontend", "user interface", "css", "网页", "前端", "界面", "按钮", "布局")),
    ("release", "发布部署", "Publishing versions, deploying services and restarting them.",
     ("release", "deploy", "deployment", "rollout", "发版", "部署", "上线")),
)

_ENTRY = "kind IN ('fact', 'rule', 'skill')"
_IN_SCOPE = f"""
SELECT n.*, (SELECT json_group_array(dst) FROM edges WHERE src = n.id AND rel = 'REQUIRES') AS requires,
  (SELECT json_group_array(dst) FROM edges WHERE src = n.id AND rel = 'CUE') AS cues
FROM nodes n WHERE n.valid_until IS NULL AND n.state != 'archived' AND n.{_ENTRY}
  AND EXISTS (SELECT 1 FROM edges r WHERE r.src = n.id AND r.rel = 'REQUIRES')
  AND NOT EXISTS (SELECT 1 FROM edges r WHERE r.src = n.id AND r.rel = 'REQUIRES'
    AND r.dst NOT IN (SELECT value FROM json_each(:active)))
  AND NOT EXISTS (SELECT 1 FROM edges x WHERE x.src = n.id AND x.rel = 'EXCEPT'
    AND x.dst IN (SELECT value FROM json_each(:active)))
  AND n.id NOT IN (SELECT node FROM session_shown WHERE session = :session)
"""


class MemoryNotReady(RuntimeError):
    """No store exists yet; ``mpclaude-memory setup`` creates or restores it."""


class MemoryRefused(ValueError):
    """A change that was not made. The text is for the model; ``code`` and ``fields`` let a page say it in its own words."""

    def __init__(self, code: str, text: str, **fields: Any) -> None:
        super().__init__(text)
        self.code, self.fields = code, fields


class MemoryChanged(MemoryRefused):
    """The value a change was based on is no longer the stored one."""

    def __init__(self, what: str) -> None:
        super().__init__("changed", f"{what} has changed since it was opened")


@dataclass(frozen=True)
class Anchors:
    """The scopes that are certain when a session starts: this machine and this project."""

    machine: str
    project: Path

    @classmethod
    def of(cls, directory: str | Path, state: Path) -> Anchors:
        """Anchors of a session started in ``directory``; ``setup`` records the machine name in the state folder."""
        try:
            machine = (state / MACHINE_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            machine = ""
        return cls(machine or computer_name(), project_root(directory))

    @property
    def machine_id(self) -> str:
        return f"machine:{slug(self.machine)}"

    @property
    def project_id(self) -> str:
        """Folder name plus a digest of its place below the home folder, so a restored store finds its projects again."""
        home = Path(os.path.realpath(Path.home()))
        place = f"~/{self.project.relative_to(home)}" if self.project.is_relative_to(home) else str(self.project)
        return f"project:{slug(self.project.name)}-{hashlib.sha256(place.encode()).hexdigest()[:8]}"


@dataclass(frozen=True)
class Source:
    """Who makes a change and where it came from."""

    actor: str = "agent"
    session: str = ""
    quote: str = ""


@dataclass(frozen=True)
class Reading:
    """What a session is told: the entries to show, the skills to point at, and the scopes behind them."""

    entries: tuple[dict[str, Any], ...] = ()
    skills: tuple[dict[str, Any], ...] = ()
    scopes: tuple[str, ...] = ()
    raised: tuple[str, ...] = ()
    hidden: int = 0
    elsewhere: tuple[tuple[str, int], ...] = ()


def state_folder(env: Mapping[str, str] | None = None) -> Path:
    """Folder of the store and of the hooks' session files."""
    source = os.environ if env is None else env
    chosen = (source.get(STATE_ENV) or "").strip()
    return Path(chosen).expanduser() if chosen else plugin_state_dir("memory", env=source)


def project_root(directory: str | Path) -> Path:
    """The main checkout that ``directory`` belongs to: subfolders and worktrees of a repository are one project."""
    start = Path(os.path.realpath(directory))
    for folder in (start, *start.parents):
        marker = folder / ".git"
        if marker.is_dir():
            return folder
        if marker.is_file():
            pointer = re.match(r"gitdir:\s*(.+)", marker.read_text(encoding="utf-8", errors="replace"))
            target = os.path.normpath(folder / pointer[1].strip()) if pointer else ""
            worktree = re.fullmatch(r"(.+)/\.git/worktrees/[^/]+", target)
            return Path(os.path.realpath(worktree[1])) if worktree else folder
    return start


def computer_name() -> str:
    """The name the owner gave this computer; the network name only where macOS keeps none."""
    named = run_argv(["/usr/sbin/scutil", "--get", "LocalHostName"], timeout=3.0) if os.path.exists("/usr/sbin/scutil") else None
    name = named.stdout.decode("utf-8", "replace").strip() if named is not None and named.returncode == 0 else ""
    return name or socket.gethostname().partition(".")[0]


def slug(text: str) -> str:
    """Lower-case identifier of a scope; Chinese characters are kept."""
    plain = re.sub(r"[^a-z0-9\u4e00-\u9fff._-]+", "-", text.strip().lower()).strip("-.")
    return plain[:64] or hashlib.sha256(text.encode()).hexdigest()[:12]


def now_ms() -> int:
    return int(time.time() * 1000)


class Change:
    """One reversible change: the first ``touch`` of a node keeps its old value, ``finish`` stores what became of it."""

    def __init__(self, conn: sqlite3.Connection, action: str, source: Source) -> None:
        self.conn, self.action, self.source = conn, action, source
        self.id = uuid.uuid4().hex[:12]
        self.before: dict[str, str | None] = {}

    def touch(self, node: str) -> None:
        if node not in self.before:
            self.before[node] = _image(self.conn, node)

    def finish(self, *, undone: bool = False) -> list[str]:
        """Record every node that really changed and return their ids."""
        changed = []
        for node, before in self.before.items():
            after = _image(self.conn, node)
            if after == before:
                continue
            previous = json.loads(before) if before is not None else None
            if previous and previous["kind"] in KINDS:
                version = max(now_ms(), previous["updated_ms"] + 1)
                self.conn.execute("UPDATE nodes SET updated_ms = ? WHERE id = ?", (version, node))
                after = _image(self.conn, node)
            _index(self.conn, node)
            if node.startswith("skill:"):
                _next_revision(self.conn)  # The files, not their derived index, own the reversible journal.
            else:
                _log(self.conn, self.id, self.action, node, before, after, self.source, undone=undone)
            changed.append(node)
        return changed


def _next_revision(conn: sqlite3.Connection) -> int:
    return conn.execute("UPDATE meta SET value = value + 1 WHERE key = 'revision' RETURNING value").fetchone()[0]


def _log(conn: sqlite3.Connection, change: str, action: str, target: str, before: str | None, after: str | None,
         source: Source, *, undone: bool = False) -> None:
    conn.execute("INSERT INTO history (id, change, at_ms, actor, session, action, target, before, after, undone) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (_next_revision(conn), change, now_ms(), source.actor, source.session, action, target, before, after, int(undone)))


_IMAGE_COLUMNS = ("id", "kind", "scope_type", "title", "summary", "body", "aliases", "source_session", "source_project",
                  "source_quote", "pinned", "reinforced", "state", "valid_from", "valid_until", "updated_ms")


def _image(conn: sqlite3.Connection, node: str) -> str | None:
    """A node with its outgoing edges as text, without the counters that reading changes."""
    row = conn.execute(f"SELECT {', '.join(_IMAGE_COLUMNS)} FROM nodes WHERE id = ?", (node,)).fetchone()
    if row is None:
        return None
    edges = conn.execute("SELECT rel, dst FROM edges WHERE src = ? ORDER BY rel, dst", (node,)).fetchall()
    return json.dumps({**dict(row), "edges": [list(edge) for edge in edges]}, ensure_ascii=False, sort_keys=True)


def _put_image(conn: sqlite3.Connection, node: str, image: str | None) -> None:
    """Give a node an earlier value. What did not exist is retired, never deleted; a scope still in use stays."""
    if image is None:
        used = conn.execute("SELECT 1 FROM edges e JOIN nodes n ON n.id = e.src WHERE e.dst = ? AND n.valid_until IS NULL "
                            "AND e.rel != 'SUPERSEDES'", (node,)).fetchone()
        if used is None:
            conn.execute("UPDATE nodes SET valid_until = ?, updated_ms = ? WHERE id = ?", (now_ms(), now_ms(), node))
        return
    values = json.loads(image)
    edges = values.pop("edges")
    columns = [name for name in _IMAGE_COLUMNS if name != "id"]
    conn.execute(f"UPDATE nodes SET {', '.join(f'{name} = :{name}' for name in columns)} WHERE id = :id", values)
    conn.execute("DELETE FROM edges WHERE src = ?", (node,))
    conn.executemany("INSERT INTO edges (src, rel, dst) VALUES (?, ?, ?)", [(node, rel, dst) for rel, dst in edges])


def _index(conn: sqlite3.Connection, node: str) -> None:
    conn.execute("DELETE FROM terms WHERE node = ?", (node,))
    row = conn.execute("SELECT * FROM nodes WHERE id = ? AND valid_until IS NULL", (node,)).fetchone()
    if row is not None:
        text = "\n".join((row["title"], row["summary"], row["body"], *json.loads(row["aliases"])))
        conn.executemany("INSERT INTO terms (term, node) VALUES (?, ?)", [(term, node) for term in terms(text)])


class MemoryStore:
    """The graph. Each memory change is transactional; permanent deletion leaves no undo record."""

    def __init__(self, state: Path, *, create: bool = False) -> None:
        self.state = state
        self.path = state / DB_NAME
        if not create and not self.path.is_file():
            raise MemoryNotReady("personal memory is not set up on this machine")
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = SqliteStore(self.path, _MIGRATIONS)
        self.db.read(lambda c: c.execute("PRAGMA secure_delete = ON"))
        if self.meta("store_id") is None:
            self.db.transaction(self._begin)

    @staticmethod
    def _begin(conn: sqlite3.Connection) -> None:
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('store_id', ?)", (uuid.uuid4().hex,))
        _ensure_scope(conn, OWNER, "所有项目", summary="Holds in every project")
        for key, title, summary, aliases in _STARTING_TOPICS:
            _ensure_scope(conn, f"task_kind:{key}", title, summary=summary, aliases=(*aliases, key))

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def meta(self, key: str) -> str | None:
        row = self.db.read(lambda c: c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone())
        return row[0] if row else None

    def set_meta(self, **values: str) -> None:
        self.db.transaction(lambda c: c.executemany(
            "INSERT INTO meta VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", list(values.items())))

    # -- changes ---------------------------------------------------------------------------------------------

    def save(
        self, anchors: Anchors | None, *, title: str, summary: str, requires: Sequence[str], kind: str = "rule", body: str = "",
        excepts: Sequence[str] = (), cues: Sequence[str] = (), aliases: Mapping[str, Sequence[str]] | None = None,
        context: Sequence[Sequence[str]] = (), supersedes: str = "", entry: str = "", pinned: bool | None = None,
        base: int | None = None, source: Source = Source(),
    ) -> dict[str, Any]:
        """Add an entry, or replace the one named by ``entry`` or having the same title and requirements.

        ``aliases`` adds names to scopes, ``context`` links scope pairs. An edit by the user keeps where the entry came
        from. Raises ``ValueError`` when the text is too long, holds private data, or a scope cannot be resolved, and
        ``MemoryChanged`` when ``base`` is not the time of the stored value.
        """
        title, summary, body = " ".join(title.split()), " ".join(summary.split()), body.strip()
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}; skills are written with skill_manage")
        if not title or not summary:
            raise MemoryRefused("missing", "title and summary are both required")
        for name, text, limit in (("title", title, TITLE_LIMIT), ("summary", summary, SUMMARY_LIMIT), ("body", body, BODY_LIMIT)):
            if len(text) > limit:
                raise MemoryRefused("too_long", f"{name} has {len(text)} characters, the limit is {limit}; put detail into body or a skill",
                                    field=name, size=len(text), limit=limit)
        refuse_private("\n".join((title, summary, body, source.quote, *(name for names in (aliases or {}).values() for name in names))))
        if not requires:
            raise MemoryRefused("no_scope", "requires is needed: name at least one scope, project:current when unsure")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            change = Change(conn, "save", source)
            for ref, names in (aliases or {}).items():
                _resolve(conn, change, ref, anchors, names)
            links = {rel: list(dict.fromkeys(_resolve(conn, change, ref, anchors) for ref in refs))
                     for rel, refs in (("REQUIRES", requires), ("EXCEPT", excepts), ("CUE", cues))}
            clash = set(links["REQUIRES"]) & set(links["EXCEPT"])
            if clash:
                raise MemoryRefused("both", f"an entry cannot both require and exclude {', '.join(sorted(clash))}")
            links["CUE"] = [scope for scope in links["CUE"] if scope not in links["REQUIRES"]]
            for pair in context:
                if len(pair) != 2:
                    raise ValueError("each context link is a pair of scopes")
                _link_context(conn, change, *(_resolve(conn, change, ref, anchors) for ref in pair))

            node = entry or _same_entry(conn, kind, title, links["REQUIRES"]) or f"mem:{uuid.uuid4().hex[:10]}"
            stored = conn.execute(f"SELECT * FROM nodes WHERE id = ? AND {_ENTRY}", (node,)).fetchone()
            if entry and (stored is None or stored["kind"] == "skill"):
                raise ValueError(f"there is no entry {entry}")
            _require_base(stored, base)
            old = _live_entry(conn, supersedes) if supersedes and supersedes != node else None
            origin = (source.session, anchors.project_id if anchors else "", source.quote)
            if stored is not None and source.actor == "user":
                origin = (stored["source_session"], stored["source_project"], stored["source_quote"])
            change.touch(node)
            keep_pin = bool(stored["pinned"]) if stored is not None and pinned is None else bool(pinned)
            now = now_ms()
            conn.execute(
                "INSERT INTO nodes (id, kind, title, summary, body, source_session, source_project, source_quote, pinned, "
                "valid_from, updated_ms, used_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
                "kind = excluded.kind, title = excluded.title, summary = excluded.summary, body = excluded.body, "
                "source_session = excluded.source_session, source_project = excluded.source_project, "
                "source_quote = excluded.source_quote, pinned = excluded.pinned, state = 'active', valid_until = NULL, "
                "reinforced = reinforced + 1, updated_ms = excluded.updated_ms",
                (node, kind, title, summary, body, *origin, int(keep_pin), now, now, now))
            conn.execute("DELETE FROM edges WHERE src = ? AND rel IN ('REQUIRES', 'EXCEPT', 'CUE')", (node,))
            conn.executemany("INSERT INTO edges (src, rel, dst) VALUES (?, ?, ?)",
                             [(node, rel, scope) for rel, scopes in links.items() for scope in scopes])
            if old is not None:
                change.touch(old["id"])
                conn.execute("UPDATE nodes SET valid_until = ?, updated_ms = ? WHERE id = ?", (now, now, old["id"]))
                conn.execute("INSERT OR IGNORE INTO edges (src, rel, dst) VALUES (?, 'SUPERSEDES', ?)", (node, old["id"]))
            change.finish()
            close = [other for other in self._similar(conn, f"{title}\n{summary}") if other["id"] not in (node, supersedes)]
            return {"id": node, "new": stored is None, "requires": links["REQUIRES"], "excepts": links["EXCEPT"],
                    "cues": links["CUE"], "similar": close[:3]}

        return self.db.transaction(write)

    def add_exception(self, anchors: Anchors, entry: str, scope: str, *, source: Source = Source()) -> dict[str, Any]:
        """Hide an entry wherever ``scope`` is active, leaving it in force everywhere else."""
        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            _live_entry(conn, entry)
            change = Change(conn, "except", source)
            hidden = _resolve(conn, change, scope, anchors)
            if conn.execute("SELECT 1 FROM edges WHERE src = ? AND rel = 'REQUIRES' AND dst = ?", (entry, hidden)).fetchone():
                raise ValueError(f"{entry} only applies in {hidden}; retire it instead of excluding that scope")
            change.touch(entry)
            conn.execute("DELETE FROM edges WHERE src = ? AND rel = 'CUE' AND dst = ?", (entry, hidden))
            conn.execute("INSERT OR IGNORE INTO edges (src, rel, dst) VALUES (?, 'EXCEPT', ?)", (entry, hidden))
            change.finish()
            return {"id": entry, "except": hidden}

        return self.db.transaction(write)

    def retire(self, entry: str, *, base: int | None = None, source: Source = Source()) -> dict[str, Any]:
        """End an entry that no longer holds. It stays in the history and can be brought back."""
        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            stored = _live_entry(conn, entry)
            _require_base(stored, base)
            title = stored["title"]
            change = Change(conn, "retire", source)
            change.touch(entry)
            conn.execute("UPDATE nodes SET valid_until = ?, updated_ms = ? WHERE id = ?", (now_ms(), now_ms(), entry))
            change.finish()
            return {"id": entry, "title": title}

        return self.db.transaction(write)

    def restore(self, entry: str, *, base: int, source: Source = Source()) -> dict[str, Any]:
        """Restore an exact retired (or auto-archived) entry at the supplied version, with history and indexing."""
        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            stored = _checked_entry(conn, entry, base)
            if stored["valid_until"] is None and stored["state"] != "archived":
                raise MemoryChanged(entry)
            change = Change(conn, "restore", source)
            change.touch(entry)
            conn.execute("UPDATE nodes SET valid_until = NULL, state = 'active', used_ms = ? WHERE id = ?", (now_ms(), entry))
            change.finish()
            return {"id": entry, "title": stored["title"]}

        return self.db.transaction(write)

    def purge(self, entry: str, *, base: int) -> None:
        """Permanently remove an exact entry at the supplied version, including its history and graph references."""
        def write(conn: sqlite3.Connection) -> None:
            _checked_entry(conn, entry, base)
            _purge_node(conn, entry)
            _next_revision(conn)

        self.db.transaction(write)

    def rename_scope(self, scope: str, names: Sequence[str], *, base: int | None = None, source: Source = Source()) -> list[str]:
        """Give a scope exactly these names, by which messages are recognized; return those that can be used."""
        refuse_private("\n".join(names))

        def write(conn: sqlite3.Connection) -> list[str]:
            row = conn.execute("SELECT * FROM nodes WHERE id = ? AND kind = 'scope' AND valid_until IS NULL AND id != ?", (scope, OWNER)).fetchone()
            if row is None:
                raise ValueError(f"there is no scope {scope} with names")
            _require_base(row, base)
            change = Change(conn, "names", source)
            change.touch(scope)
            kept = clean_names(names)
            conn.execute("UPDATE nodes SET aliases = ?, updated_ms = ? WHERE id = ?", (json.dumps(kept, ensure_ascii=False), now_ms(), scope))
            change.finish()
            return kept

        return self.db.transaction(write)

    def rollback(self, entry: str, *, source: Source = Source(), change_id: int | None = None) -> dict[str, Any]:
        """Undo the latest change of an entry, with everything that changed together with it.

        With an explicit change ID, an outdated request cannot undo a different change. Refused while another entry
        of the group has changed since.
        """
        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            last = conn.execute("SELECT id, change, action, before FROM history WHERE target = ? AND NOT undone ORDER BY id DESC LIMIT 1",
                                (entry,)).fetchone()
            if change_id is not None and (last is None or last["id"] != change_id):
                raise MemoryChanged(entry)
            if last is None:
                raise MemoryRefused("undo_none", f"there is no change of {entry} left to undo")
            rows = conn.execute("SELECT * FROM history WHERE change = ? ORDER BY id DESC", (last["change"],)).fetchall()
            change = Change(conn, "rollback", source)
            for row in rows:
                later = conn.execute("SELECT 1 FROM history WHERE target = ? AND id > ? AND NOT undone", (row["target"], row["id"])).fetchone()
                is_scope = row["target"].partition(":")[0] in SCOPE_TYPES
                if later is not None and not is_scope:
                    raise MemoryRefused("undo_later", f"{row['target']} was changed again later; undo that change first")
                if later is None:
                    change.touch(row["target"])
                    _put_image(conn, row["target"], row["before"])
            change.finish(undone=True)
            conn.execute("UPDATE history SET undone = 1 WHERE change = ?", (last["change"],))
            return {"id": entry, "undone": last["action"], "exists": last["before"] is not None}

        return self.db.transaction(write)

    def put_skills(self, skills: Mapping[str, tuple[str, Sequence[str]] | None], *, source: Source = Source("sync")) -> list[str]:
        """Make the skill nodes match the skill files, given as ``name -> (description, scopes that call for it)``.

        None leaves a skill as it is known, for a file that cannot be read at the moment.
        """
        def write(conn: sqlite3.Connection) -> list[str]:
            change = Change(conn, "skills", source)
            present = {row["id"]: row for row in conn.execute("SELECT * FROM nodes WHERE kind = 'skill'").fetchall()}
            for node, row in present.items():
                if node.removeprefix("skill:") not in skills and row["valid_until"] is None:
                    change.touch(node)
                    conn.execute("UPDATE nodes SET valid_until = ?, updated_ms = ? WHERE id = ?", (now_ms(), now_ms(), node))
            for name, known_as in skills.items():
                if known_as is None:
                    continue
                description, scopes = known_as
                node, now = f"skill:{name}", now_ms()
                cues = sorted({_resolve(conn, change, ref, None) for ref in scopes if _names_topic(ref)})
                known = [row[0] for row in conn.execute("SELECT dst FROM edges WHERE src = ? AND rel = 'CUE' ORDER BY dst", (node,))]
                row = present.get(node)
                if row is not None and (row["summary"], row["valid_until"], known) == (description, None, cues):
                    continue
                change.touch(node)
                conn.execute("INSERT INTO nodes (id, kind, title, summary, valid_from, updated_ms, used_ms) VALUES (?, 'skill', ?, ?, ?, ?, ?) "
                             "ON CONFLICT (id) DO UPDATE SET summary = excluded.summary, state = 'active', valid_until = NULL, "
                             "updated_ms = excluded.updated_ms", (node, name, description, now, now, now))
                conn.execute("DELETE FROM edges WHERE src = ?", (node,))
                conn.executemany("INSERT INTO edges (src, rel, dst) VALUES (?, ?, ?)",
                                 [(node, "REQUIRES", OWNER), *((node, "CUE", scope) for scope in cues)])
            return change.finish()

        return self.db.transaction(write)

    def log_file(self, action: str, target: str, before: str | None, after: str | None, source: Source, *, undone: bool = False) -> None:
        """Keep the old and new text of a skill file."""
        self.db.transaction(lambda c: _log(c, uuid.uuid4().hex[:12], action, target, before, after, source, undone=undone))

    def last_file_change(self, prefix: str, *, active: bool) -> sqlite3.Row | None:
        """The latest undoable operation of the active skill, or latest retirement if no active skill exists."""
        return self.db.read(lambda c: c.execute(
            "SELECT * FROM history WHERE substr(target, 1, ?) = ? AND NOT undone "
            "AND CASE WHEN ? THEN archive = '' ELSE archive != '' AND action = 'delete' END ORDER BY id DESC LIMIT 1",
            (len(prefix), prefix, active)).fetchone())

    def move_skill_history(self, name: str, handle: str, *, archived: bool, source: Source, undo_create: str = "") -> None:
        """Partition a skill's file journal by exact archive handle, or return that journal to the active generation."""
        prefix = f"skill:{name}/"

        def write(conn: sqlite3.Connection) -> None:
            if archived:
                if undo_create:
                    conn.execute("UPDATE history SET undone = 1 WHERE change = ?", (undo_create,))
                    _log(conn, uuid.uuid4().hex[:12], "rollback", prefix, None, None, source, undone=True)
                else:
                    _log(conn, uuid.uuid4().hex[:12], "delete", prefix, handle, None, source)
            else:
                conn.execute("UPDATE history SET undone = 1 WHERE target = ? AND archive = ? AND action = 'delete'", (prefix, handle))
                _log(conn, uuid.uuid4().hex[:12], "restore", prefix, None, None, source, undone=True)
            conn.execute("UPDATE history SET archive = ? WHERE substr(target, 1, ?) = ? AND archive = ?",
                         (handle if archived else "", len(prefix), prefix, "" if archived else handle))
            if archived:
                _purge_node(conn, f"skill:{name}")

        self.db.transaction(write)

    def purge_skill(self, name: str, *, handle: str = "", remove: Callable[[], None]) -> None:
        """Remove only the supplied skill generation, committing its journal cleanup after file removal succeeds."""
        prefix = f"skill:{name}/"

        def write(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM history WHERE substr(target, 1, ?) = ? AND archive = ?", (len(prefix), prefix, handle))
            if not handle or conn.execute("SELECT 1 FROM nodes WHERE id = ? AND valid_until IS NULL", (f"skill:{name}",)).fetchone() is None:
                _purge_node(conn, f"skill:{name}")
            _next_revision(conn)
            remove()

        self.db.transaction(write)

    def mark_undone(self, change: str) -> None:
        self.db.transaction(lambda c: c.execute("UPDATE history SET undone = 1 WHERE change = ?", (change,)))

    def last_change(self) -> int:
        """Monotonic store revision, including permanent deletions that leave no history row."""
        return int(self.meta("revision") or 0)

    def changes_since(self, change: int, *, actor: str, session: str) -> list[str]:
        """What one author changed after ``change``, one short line for each entry or skill."""
        rows = self.db.read(lambda c: c.execute(
            "SELECT h.target, h.before, h.after, n.title FROM history h LEFT JOIN nodes n ON n.id = h.target "
            "WHERE h.id > ? AND h.actor = ? AND h.session = ? ORDER BY h.id", (change, actor, session)).fetchall())
        lines: dict[str, str] = {}
        for row in rows:
            kind, _, name = row["target"].partition(":")
            if kind == "skill":
                name = name.partition("/")[0]
                lines.setdefault(f"skill:{name}", f"{'改了' if row['before'] else '新增'}技能 {name}")
            elif kind not in SCOPE_TYPES:
                ended = json.loads(row["after"])["valid_until"] is not None
                lines[row["target"]] = f"{'停用' if ended else '改了' if row['before'] else '记下'}「{row['title']}」"
        return list(lines.values())

    # -- reading ---------------------------------------------------------------------------------------------

    def knows(self, session: str) -> bool:
        """Whether a session was told what holds at its start."""
        return self.db.read(lambda c: c.execute("SELECT 1 FROM session_scopes WHERE session = ? LIMIT 1", (session,)).fetchone()) is not None

    def read_start(self, anchors: Anchors, session: str, *, keep_scopes: bool = False) -> Reading:
        """What holds from the start: entries whose scopes are certain. ``keep_scopes`` is for a compacted session.

        A compacted session has lost what it was shown, but its subject is the same, so the scopes raised in it stay.
        """
        def read(conn: sqlite3.Connection) -> Reading:
            name = anchors.project.name
            _ensure_scope(conn, anchors.machine_id, anchors.machine, aliases=(anchors.machine,))
            _ensure_scope(conn, anchors.project_id, name, aliases=() if name.lower() in GENERIC_FOLDERS else (name,))
            conn.execute("DELETE FROM session_shown WHERE session = ?", (session,))
            if not keep_scopes:
                conn.execute("DELETE FROM session_scopes WHERE session = ?", (session,))
            active = _with_context(conn, {OWNER, anchors.machine_id, anchors.project_id} | _session_scopes(conn, session))
            _activate(conn, session, active)
            weights = _weights(conn)
            found = _in_scope(conn, active, session)
            entries = sorted((row for row in found if row["kind"] != "skill"), key=lambda row: _start_rank(row, weights), reverse=True)
            shown = _fit(entries, START_ITEMS, START_CHARS)
            _mark_shown(conn, session, shown)
            skills = sorted((row for row in found if row["kind"] == "skill"),
                            key=lambda row: (row["state"] == "active", row["used_ms"]), reverse=True)
            elsewhere = conn.execute(
                "SELECT s.id, count(*) AS entries FROM nodes s JOIN edges e ON e.dst = s.id AND e.rel = 'REQUIRES' "
                "JOIN nodes n ON n.id = e.src AND n.valid_until IS NULL AND n.state != 'archived' WHERE s.scope_type IN "
                "('task_kind', 'domain', 'tool') AND s.valid_until IS NULL GROUP BY s.id ORDER BY entries DESC, s.id LIMIT 15").fetchall()
            return Reading(tuple(shown), tuple(skills), tuple(sorted(active)), hidden=len(entries) - len(shown),
                           elsewhere=tuple((row["id"], row["entries"]) for row in elsewhere if row["id"] not in active))

        return self.db.transaction(read)

    def read_turn(self, anchors: Anchors, session: str, prompt: str, reply: str = "") -> Reading:
        """What a message adds: entries about scopes it raises, and entries in scope that it is plainly about.

        ``reply`` is the assistant's text before the message. It may raise a topic, but never a project, machine or
        audience. Nothing is shown twice in a session.
        """
        if needs_no_lookup(prompt):
            return Reading()

        def read(conn: sqlite3.Connection) -> Reading:
            known = _with_context(conn, {OWNER, anchors.machine_id, anchors.project_id} | _session_scopes(conn, session))
            words = terms(prompt)
            fit = _lexical(conn, words, "n.valid_until IS NULL AND n.state != 'archived'")
            strength = _raised_scopes(conn, prompt.lower(), reply[-REPLY_TAIL:].lower(), fit)
            for scope in _with_context(conn, set(strength)) - known - set(strength):
                strength[scope] = 0.7
            raised = set(strength) - known
            active = known | raised
            if not strength and not any(score >= ENTRY_WORDS for score in fit.values()):
                return Reading(scopes=tuple(sorted(known)))
            weights = _weights(conn)
            scored: list[tuple[float, dict[str, Any]]] = []
            for row in _in_scope(conn, active, session):
                about, touched = fit.get(row["id"], 0.0), [scope for scope in row["requires"] if scope in strength]
                cued = [scope for scope in row["cues"] if scope in strength]
                if not touched and not cued and about < ENTRY_WORDS:
                    continue
                score = (sum(1.25 * strength[scope] * weights[scope] for scope in touched)
                         + sum(0.65 * strength[scope] * weights[scope] for scope in cued) + min(0.75, 0.55 * about)
                         + (0.7 if any(scope in raised and scope.partition(":")[0] in RESTRICTIVE for scope in touched) else 0.0))
                if score >= TURN_SCORE or about >= ENTRY_WORDS:
                    scored.append((score, row))
            scored.sort(key=lambda item: (item[0], item[1]["state"] == "active", item[1]["updated_ms"]), reverse=True)
            entries = _fit([row for _score, row in scored if row["kind"] != "skill"], TURN_ITEMS, TURN_CHARS)
            skills = [row for _score, row in scored if row["kind"] == "skill"][:TURN_SKILLS]
            _activate(conn, session, raised)
            _mark_shown(conn, session, [*entries, *skills])
            return Reading(tuple(entries), tuple(skills), tuple(sorted(active)), tuple(sorted(raised)))

        return self.db.transaction(read)

    def standing(self, anchors: Anchors, session: str) -> list[str]:
        """Titles of the pinned entries that hold now. Other entries are told once in a session; these come with every message."""
        def read(conn: sqlite3.Connection) -> list[str]:
            active = _with_context(conn, {OWNER, anchors.machine_id, anchors.project_id} | _session_scopes(conn, session))
            return [row["title"] for row in _in_scope(conn, active, "") if row["pinned"]]

        return self.db.read(read)

    def explore(self, anchors: Anchors, query: str = "", scope: str = "", *, limit: int = 15) -> dict[str, Any]:
        """Search every entry, open one scope or entry, or list the scopes when neither is given."""
        limit = max(1, min(limit, 50))
        if scope:
            return self.db.transaction(lambda conn: _open_node(conn, _find_scope(conn, scope, anchors) or scope, limit))
        if not query.strip():
            return self.db.read(_list_scopes)

        def search(conn: sqlite3.Connection) -> dict[str, Any]:
            fit = _lexical(conn, terms(query), "n.valid_until IS NULL", floor=0.0)
            best = sorted(fit.items(), key=lambda item: item[1], reverse=True)[:limit]
            return {"query": query, "results": [{**_shown_node(conn, node), "fit": round(score, 2)} for node, score in best]}

        return self.db.read(search)

    def _similar(self, conn: sqlite3.Connection, text: str) -> list[dict[str, Any]]:
        fit = _lexical(conn, terms(text), f"n.valid_until IS NULL AND n.{_ENTRY}")
        best = sorted(((score, node) for node, score in fit.items() if score >= 0.6), reverse=True)[:5]
        return [{"id": node, "title": conn.execute("SELECT title FROM nodes WHERE id = ?", (node,)).fetchone()[0]} for _score, node in best]

    def summary(self) -> dict[str, Any]:
        """Counts for ``status``."""
        def read(conn: sqlite3.Connection) -> dict[str, Any]:
            kinds = dict(conn.execute("SELECT kind, count(*) FROM nodes WHERE valid_until IS NULL GROUP BY kind").fetchall())
            states = dict(conn.execute(f"SELECT state, count(*) FROM nodes WHERE valid_until IS NULL AND {_ENTRY} GROUP BY state").fetchall())
            return {"kinds": kinds, "states": states, "changes": conn.execute("SELECT count(*) FROM history").fetchone()[0]}

        return self.db.read(read)


def _checked_entry(conn: sqlite3.Connection, entry: str, base: int) -> sqlite3.Row:
    if type(base) is not int:
        raise MemoryRefused("base_required", "the entry version is required")
    row = conn.execute("SELECT * FROM nodes WHERE id = ? AND kind IN ('fact', 'rule')", (entry,)).fetchone()
    if row is None:
        raise MemoryChanged(entry)
    _require_base(row, base)
    return row


def _purge_node(conn: sqlite3.Connection, node: str) -> None:
    conn.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (node, node))
    conn.execute("DELETE FROM terms WHERE node = ?", (node,))
    conn.execute("DELETE FROM session_shown WHERE node = ?", (node,))
    conn.execute("DELETE FROM nodes WHERE id = ?", (node,))
    conn.execute("DELETE FROM history WHERE target = ?", (node,))
    # Graph images keep outgoing edges. Strip the forgotten destination even in already-undone images.
    for row in conn.execute("SELECT id, target, before, after FROM history WHERE target NOT LIKE 'skill:%/%' "
                            "AND (instr(before, ?) OR instr(after, ?))", (json.dumps(node), json.dumps(node))).fetchall():
        if row["target"].partition(":")[0] not in ("mem", "skill", *SCOPE_TYPES):
            continue
        kept = {}
        for column in ("before", "after"):
            if row[column] is None:
                continue
            image = json.loads(row[column])
            edges = [edge for edge in image["edges"] if edge[1] != node]
            if edges != image["edges"]:
                image["edges"] = edges
                kept[column] = json.dumps(image, ensure_ascii=False, sort_keys=True)
        if kept:
            conn.execute("UPDATE history SET before = ?, after = ? WHERE id = ?",
                         (kept.get("before", row["before"]), kept.get("after", row["after"]), row["id"]))


def _require_base(row: Mapping[str, Any] | None, base: int | None) -> None:
    if base is not None and row is not None and row["updated_ms"] != base:
        raise MemoryChanged(row["id"])


def refuse_private(text: str) -> None:
    """Raise ``ValueError`` when a text must not be remembered."""
    if (found := private_data(text)) is not None:
        raise MemoryRefused("private", f"the text looks like it contains {found}; memory does not store that. Leave it out and say what to do instead", kind=found)


# -- scopes --------------------------------------------------------------------------------------------------


def _ensure_scope(conn: sqlite3.Connection, scope: str, title: str, *, summary: str = "", aliases: Iterable[str] = ()) -> None:
    """Create a scope, bring a retired one back, or add names to it."""
    row = conn.execute("SELECT * FROM nodes WHERE id = ?", (scope,)).fetchone()
    names = clean_names((*(json.loads(row["aliases"]) if row else ()), *aliases))
    now = now_ms()
    if row is None:
        conn.execute("INSERT INTO nodes (id, kind, scope_type, title, summary, aliases, valid_from, updated_ms, used_ms) "
                     "VALUES (?, 'scope', ?, ?, ?, ?, ?, ?, ?)",
                     (scope, scope.partition(":")[0], title, summary, json.dumps(names, ensure_ascii=False), now, now, now))
    elif row["valid_until"] is not None or names != json.loads(row["aliases"]):
        conn.execute("UPDATE nodes SET aliases = ?, valid_until = NULL, updated_ms = ? WHERE id = ?",
                     (json.dumps(names, ensure_ascii=False), now, scope))
    else:
        return
    _index(conn, scope)


def _find_scope(conn: sqlite3.Connection, ref: str, anchors: Anchors | None) -> str | None:
    """The stored scope a reference means: ``project:current``, an id, or a name used for a scope of that type."""
    kind, _, key = ref.strip().partition(":")
    kind, key = kind.strip().lower(), key.strip()
    if kind in ("user", "global"):
        return OWNER
    if anchors is not None and key.lower() == "current" and kind in ("project", "machine"):
        return anchors.project_id if kind == "project" else anchors.machine_id
    wanted = {key.lower(), key.lower().replace("-", " ").replace("_", " ")}
    rows = conn.execute("SELECT id, title, aliases FROM nodes WHERE kind = 'scope' AND scope_type = ?", (kind,)).fetchall()
    exact = f"{kind}:{slug(key)}"
    if any(row["id"] == exact for row in rows):
        return exact
    named = [row["id"] for row in rows if wanted & {name.lower() for name in (row["title"], *json.loads(row["aliases"]))}]
    return named[0] if len(named) == 1 else None


def _resolve(conn: sqlite3.Connection, change: Change, ref: str, anchors: Anchors | None, names: Iterable[str] = ()) -> str:
    """The scope a reference means, created when it is new. A project other than this one must be known already."""
    kind, _, key = ref.strip().partition(":")
    kind, key = kind.strip().lower(), key.strip()
    found = _find_scope(conn, ref, anchors)
    if found is None:
        if kind not in SCOPE_TYPES or not key:
            raise MemoryRefused("bad_scope", f"{ref!r} is not a scope; write type:name with one of {', '.join(SCOPE_TYPES)}", scope=ref)
        if kind == "project":
            raise MemoryRefused("bad_scope", f"no single known project is called {key!r}; use project:current, or an id from memory_explore", scope=ref)
        if key.lower() == "current":
            raise ValueError(f"{ref!r} cannot be resolved here; name the {kind}")
        found, names = f"{kind}:{slug(key)}", (key, key.replace("-", " ").replace("_", " "), *names)
    change.touch(found)
    title = key
    if anchors is not None and found in (anchors.project_id, anchors.machine_id):
        title = anchors.project.name if found == anchors.project_id else anchors.machine
    _ensure_scope(conn, found, title, aliases=names)
    return found


def _names_topic(ref: str) -> bool:
    """Whether a scope written by hand in a skill file can be used; others are passed over instead of failing the sync."""
    kind, _, key = ref.partition(":")
    return kind in TOPICS and bool(key.strip()) and key.strip().lower() != "current"


def _link_context(conn: sqlite3.Connection, change: Change, source: str, target: str) -> None:
    if source == target or OWNER in (source, target):
        raise ValueError("a context link joins two different scopes, neither of them the user")
    change.touch(source)
    conn.execute("INSERT OR IGNORE INTO edges (src, rel, dst) VALUES (?, 'CONTEXT', ?)", (source, target))


def _with_context(conn: sqlite3.Connection, scopes: set[str]) -> set[str]:
    """The live scopes among these, and those one ``CONTEXT`` step away."""
    listed = json.dumps(sorted(scopes))
    return {row[0] for row in conn.execute(
        "SELECT id FROM nodes WHERE kind = 'scope' AND valid_until IS NULL AND id IN (SELECT value FROM json_each(?1) UNION "
        "SELECT e.dst FROM edges e WHERE e.rel = 'CONTEXT' AND e.src IN (SELECT value FROM json_each(?1)))", (listed,))}


def _session_scopes(conn: sqlite3.Connection, session: str) -> set[str]:
    return {row[0] for row in conn.execute("SELECT scope FROM session_scopes WHERE session = ?", (session,))}


def _activate(conn: sqlite3.Connection, session: str, scopes: Iterable[str]) -> None:
    now = now_ms()
    for scope in scopes:
        conn.execute("INSERT OR REPLACE INTO session_scopes VALUES (?, ?, ?)", (session, scope, now))
        conn.execute("UPDATE nodes SET used_ms = ?, hits = hits + 1 WHERE id = ?", (now, scope))


def _raised_scopes(conn: sqlite3.Connection, prompt: str, reply: str, fit: Mapping[str, float]) -> dict[str, float]:
    """Scopes a message is about, with how surely: named by the user, named by the assistant, or fitting by its words."""
    strength: dict[str, float] = {}
    for row in conn.execute("SELECT id, scope_type, aliases FROM nodes WHERE kind = 'scope' AND valid_until IS NULL AND id != ?", (OWNER,)):
        names = json.loads(row["aliases"])
        if any(mentions(name, prompt) for name in names):
            strength[row["id"]] = 1.0
        elif row["scope_type"] in TOPICS:
            if any(mentions(name, reply) for name in names):
                strength[row["id"]] = 0.7
            if (score := fit.get(row["id"], 0.0)) >= TOPIC_WORDS:
                strength[row["id"]] = max(strength.get(row["id"], 0.0), min(0.9, score))
    votes: dict[str, float] = {}
    likely = {node: score for node, score in fit.items() if score >= 0.55}
    for row in conn.execute(
            f"SELECT e.src, e.dst FROM edges e JOIN nodes n ON n.id = e.src AND n.{_ENTRY} JOIN nodes s ON s.id = e.dst AND "
            "s.scope_type IN ('task_kind', 'domain', 'tool') WHERE e.rel IN ('REQUIRES', 'CUE') AND e.src IN "
            "(SELECT value FROM json_each(?))", (json.dumps(list(likely)),)):
        votes[row["dst"]] = votes.get(row["dst"], 0.0) + likely[row["src"]]
    for scope, vote in votes.items():
        if vote >= 0.85:
            strength[scope] = max(strength.get(scope, 0.0), min(0.9, 0.55 * vote))
    return strength


# -- entries -------------------------------------------------------------------------------------------------


def _live_entry(conn: sqlite3.Connection, entry: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM nodes WHERE id = ? AND valid_until IS NULL AND kind IN ('fact', 'rule')", (entry,)).fetchone()
    if row is None:
        raise MemoryRefused("gone", f"there is no current entry {entry}")
    return row


def _same_entry(conn: sqlite3.Connection, kind: str, title: str, requires: Sequence[str]) -> str | None:
    for row in conn.execute("SELECT id FROM nodes WHERE kind = ? AND lower(title) = lower(?) AND valid_until IS NULL", (kind, title)).fetchall():
        held = {edge[0] for edge in conn.execute("SELECT dst FROM edges WHERE src = ? AND rel = 'REQUIRES'", (row["id"],))}
        if held == set(requires):
            return row["id"]
    return None


def _in_scope(conn: sqlite3.Connection, active: set[str], session: str) -> list[dict[str, Any]]:
    """Entries whose requirements all hold, without an exception, that the session has not been shown."""
    rows = conn.execute(_IN_SCOPE, {"active": json.dumps(sorted(active)), "session": session}).fetchall()
    return [{**dict(row), "requires": json.loads(row["requires"]), "cues": json.loads(row["cues"])} for row in rows]


class _Weights(dict[str, float]):
    """How much a scope says about an entry: less the more entries hang on it."""

    def __missing__(self, _scope: str) -> float:
        return 1 / math.log(3)


def _weights(conn: sqlite3.Connection) -> _Weights:
    return _Weights((row[0], 1 / math.log(2 + row[1])) for row in conn.execute(
        "SELECT e.dst, count(DISTINCT e.src) FROM edges e JOIN nodes n ON n.id = e.src AND n.valid_until IS NULL "
        "WHERE e.rel IN ('REQUIRES', 'CUE') GROUP BY e.dst"))


_START_WEIGHT = {"project": 2.2, "audience": 2.2, "machine": 1.6}


def _start_rank(row: Mapping[str, Any], weights: Mapping[str, float]) -> tuple[Any, ...]:
    special = sum(_START_WEIGHT.get(scope.partition(":")[0], 0.7) * weights[scope] for scope in row["requires"])
    return row["pinned"], row["state"] == "active", special + 0.15 * min(5, row["reinforced"]), row["updated_ms"]


def _lexical(conn: sqlite3.Connection, words: set[str], condition: str, *, floor: float = 0.2) -> dict[str, float]:
    """How well nodes fit a set of terms: the weight they share, relative to the six weightiest terms asked for.

    Rare terms weigh more, and one shared word is little in a longer message.
    """
    if not words:
        return {}
    listed = json.dumps(sorted(words))
    total = conn.execute("SELECT count(*) FROM nodes WHERE valid_until IS NULL").fetchone()[0]
    rows = conn.execute(f"SELECT t.term, t.node FROM terms t JOIN nodes n ON n.id = t.node AND {condition} "
                        "WHERE t.term IN (SELECT value FROM json_each(?))", (listed,)).fetchall()
    held: dict[str, list[str]] = {}
    for term, node in rows:
        held.setdefault(term, []).append(node)
    weight = {term: math.log(1 + (1 + total) / (1 + len(held.get(term, ())))) for term in words}
    whole = sum(sorted(weight.values(), reverse=True)[:6])
    shared: dict[str, list[float]] = {}
    for term, nodes in held.items():
        for node in nodes:
            shared.setdefault(node, []).append(weight[term])
    scores = {node: min(1.2, sum(parts) / whole) for node, parts in shared.items()}
    return {node: score for node, score in scores.items() if score >= floor}


def _fit(rows: Sequence[dict[str, Any]], count: int, chars: int) -> list[dict[str, Any]]:
    """The first rows that stay within both limits; a long one is passed over rather than ending the list."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        size = len(entry_line(row)) + 1
        if len(kept) < count and size <= chars:
            kept.append(row)
            chars -= size
    return kept


def _mark_shown(conn: sqlite3.Connection, session: str, rows: Iterable[Mapping[str, Any]]) -> None:
    now = now_ms()
    for row in rows:
        conn.execute("INSERT OR IGNORE INTO session_shown VALUES (?, ?, ?)", (session, row["id"], now))
        conn.execute("UPDATE nodes SET used_ms = ?, hits = hits + 1 WHERE id = ?", (now, row["id"]))


def entry_line(row: Mapping[str, Any]) -> str:
    """One entry as a session sees it."""
    return f"- [{row['kind']} | {' + '.join(row['requires'])}] {row['title']}: {row['summary']} ({row['id']})"


# -- looking around ------------------------------------------------------------------------------------------


def _shown_node(conn: sqlite3.Connection, node: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node,)).fetchone()
    shown: dict[str, Any] = {"id": node, "kind": row["scope_type"] or row["kind"], "title": row["title"], "summary": row["summary"]}
    for rel, dst in conn.execute("SELECT rel, dst FROM edges WHERE src = ? ORDER BY rel, dst", (node,)):
        shown.setdefault(rel.lower(), []).append(dst)
    if row["body"]:
        shown["body"] = row["body"]
    if row["kind"] == "scope":
        shown["names"] = json.loads(row["aliases"])
    else:
        shown["updated"] = time.strftime("%Y-%m-%d", time.localtime(row["updated_ms"] / 1000))
        shown.update({"state": row["state"]} if row["state"] != "active" else {}, **({"retired": True} if row["valid_until"] else {}))
    return shown


def _open_node(conn: sqlite3.Connection, node: str, limit: int) -> dict[str, Any]:
    """A scope with what hangs on it, or an entry in full with its history. Opening an archived entry brings it back."""
    row = conn.execute("SELECT kind FROM nodes WHERE id = ?", (node,)).fetchone()
    if row is None:
        raise ValueError(f"there is no scope or entry {node}")
    shown = _shown_node(conn, node)
    if row["kind"] == "scope":
        members = conn.execute("SELECT DISTINCT n.id FROM edges e JOIN nodes n ON n.id = e.src AND n.valid_until IS NULL WHERE e.dst = ? "
                               "ORDER BY n.updated_ms DESC LIMIT ?", (node, limit)).fetchall()
        return {**shown, "members": [_shown_node(conn, member[0]) for member in members]}
    conn.execute("UPDATE nodes SET used_ms = ?, state = 'active' WHERE id = ?", (now_ms(), node))
    changes = conn.execute("SELECT at_ms, actor, action, before, undone FROM history WHERE target = ? ORDER BY id DESC LIMIT 5", (node,)).fetchall()
    return {**shown, "history": [
        {"date": time.strftime("%Y-%m-%d", time.localtime(change["at_ms"] / 1000)), "by": change["actor"], "action": change["action"],
         **({"was": json.loads(change["before"])["summary"]} if change["before"] else {}), **({"undone": True} if change["undone"] else {})}
        for change in changes]}


def _list_scopes(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT s.id, s.title, s.aliases, count(n.id) AS entries FROM nodes s LEFT JOIN edges e ON e.dst = s.id AND e.rel IN "
        "('REQUIRES', 'CUE') LEFT JOIN nodes n ON n.id = e.src AND n.valid_until IS NULL WHERE s.kind = 'scope' AND s.valid_until IS NULL "
        "GROUP BY s.id ORDER BY entries DESC, s.id").fetchall()
    return {"scopes": [{"id": row["id"], "title": row["title"], "names": json.loads(row["aliases"]), "entries": row["entries"]} for row in rows]}
