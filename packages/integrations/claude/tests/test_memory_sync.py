"""The synchronized copy, the readable pages and the daily tidy-up."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mpclaude import memory_store, memory_sync
from mpclaude.memory_store import DB_NAME, Anchors, MemoryStore
from mpclaude.memory_sync import DAY_MS, MemoryConflict, back_up, copy_due, export, lineage, restore, tidy

PLACES = [Anchors("desk", Path(f"/work/{name}")) for name in ("alpha", "beta", "gamma")]
ALPHA = PLACES[0]


@pytest.fixture
def store(tmp_path):
    with MemoryStore(tmp_path / "state", create=True) as opened:
        yield opened


def save(store, title, requires=("user:owner",), *, at=ALPHA, summary="", **more):
    return store.save(at, title=title, summary=summary or f"{title} it is", requires=requires, **more)["id"]


def health(store):
    return json.loads((store.state / "health.json").read_text())


def titles(store, at=ALPHA):
    return {row["title"] for row in store.read_start(at, "s").entries}


def later(monkeypatch, days):
    now = memory_store.now_ms()
    for module in (memory_store, memory_sync):
        monkeypatch.setattr(module, "now_ms", lambda: now + int(days * DAY_MS))


def test_a_new_machine_starts_from_the_copy(store, tmp_path):
    save(store, "Kept"), store.read_start(ALPHA, "s")
    assert back_up(store, tmp_path / "cloud") and sorted(path.name for path in (tmp_path / "cloud").iterdir()) == [DB_NAME]
    MemoryStore(tmp_path / "new", create=True).close()  # a store nobody has used gives way
    assert restore(tmp_path / "new", tmp_path / "cloud") and not restore(tmp_path / "new", tmp_path / "cloud")
    with MemoryStore(tmp_path / "new") as other:
        assert not other.knows("s") and titles(other) == {"Kept"}
        save(other, "Added there")
        assert back_up(other, tmp_path / "cloud", force=True)
    with pytest.raises(MemoryConflict):  # the copy has moved on elsewhere
        back_up(store, tmp_path / "cloud", force=True)
    assert health(store)["copy_blocked"] is True


def test_every_change_is_copied_once(store, tmp_path):
    assert not copy_due(store)
    save(store, "One")
    assert back_up(store, tmp_path) and not back_up(store, tmp_path)
    store.read_start(ALPHA, "s")
    assert not copy_due(store)
    save(store, "Two")
    assert copy_due(store) and back_up(store, tmp_path) and lineage((tmp_path / DB_NAME).read_bytes())[1] == 2


def test_a_bad_store_never_replaces_a_good_copy(store, tmp_path):
    save(store, "Good")
    back_up(store, tmp_path / "cloud")
    good = (tmp_path / "cloud" / DB_NAME).read_bytes()
    with MemoryStore(tmp_path / "blank", create=True) as blank, pytest.raises(MemoryConflict):
        back_up(blank, tmp_path / "cloud", force=True)
    store.db.close()
    raw = bytearray(store.path.read_bytes())
    raw[4096:] = b"\x5a" * (len(raw) - 4096)
    store.path.write_bytes(raw)
    try:
        with MemoryStore(store.state) as damaged:
            back_up(damaged, tmp_path / "cloud", force=True)
    except (sqlite3.DatabaseError, ValueError):
        pass
    else:
        pytest.fail("a damaged store was copied")
    assert (tmp_path / "cloud" / DB_NAME).read_bytes() == good


def test_only_the_same_line_of_copies_is_replaced(store, tmp_path):
    save(store, "One")
    for _ in range(3):
        back_up(store, tmp_path, force=True)
    with MemoryStore(tmp_path / "other", create=True) as other:
        other.set_meta(generation="9")
        with pytest.raises(MemoryConflict):
            back_up(other, tmp_path, force=True)
    assert lineage((tmp_path / DB_NAME).read_bytes()) == (store.meta("store_id"), 3)


def test_a_copy_that_opens_but_is_damaged_inside_is_noticed(store, tmp_path):
    for number in range(80):
        save(store, f"Rule {number}", summary=f"words number {number} " * 12)
    back_up(store, tmp_path)
    body = bytearray((tmp_path / DB_NAME).read_bytes())
    with sqlite3.connect(tmp_path / DB_NAME) as copy:
        size = copy.execute("PRAGMA page_size").fetchone()[0]
        root = copy.execute("SELECT rootpage FROM sqlite_master WHERE name = 'terms_node'").fetchone()[0]
    body[(root - 1) * size + 8:root * size] = bytes(size - 8)
    with pytest.raises(ValueError, match="damaged"):
        lineage(bytes(body))


def test_a_damaged_copy_is_reported_and_not_used(store, tmp_path):
    (tmp_path / DB_NAME).write_bytes(b"not a database" * 500)
    for _ in range(3):
        with pytest.raises(ValueError):
            back_up(store, tmp_path, force=True)
    assert health(store) == {"copy_failures": 3, "copy_blocked": False}
    with pytest.raises(ValueError):
        restore(tmp_path / "new", tmp_path)
    assert not (tmp_path / "new" / DB_NAME).exists()
    (tmp_path / DB_NAME).unlink()
    assert back_up(store, tmp_path, force=True) and health(store) == {"copy_failures": 0, "copy_blocked": False}


def test_pages_show_every_entry_and_disappear_with_the_last(store, tmp_path):
    entry = save(store, "图宽", ["project:current", "machine:current"], summary="图宽 5 英寸", body="细节")
    save(store, "用中文", excepts=["audience:reviewers"])
    (tmp_path / "export").mkdir()
    (tmp_path / "export" / "mine.md").write_text("my own page")
    pages = export(store, tmp_path)
    page = next(name for name in pages if name.startswith("project-"))
    text = (tmp_path / "export" / page).read_text()
    assert "图宽 5 英寸" in text and "细节" in text and entry in text and "[[machine-desk]]" in text
    assert "[[audience-reviewers]]" in (tmp_path / "export" / "global.md").read_text() and page[:-3] in (tmp_path / "export" / "INDEX.md").read_text()
    assert export(store, tmp_path) == []
    store.retire(entry)
    assert page in export(store, tmp_path) and not (tmp_path / "export" / page).exists() and (tmp_path / "export" / "mine.md").exists()


def test_a_rule_of_two_projects_moves_to_what_they_share(store):
    for place in PLACES[:2]:
        save(store, "Legend inside the plot", ["project:current"], at=place, summary="put the legend inside the plot area", cues=["task_kind:figure"])
        save(store, "Figure width", ["project:current"], at=place, summary=f"figures are {len(place.project.name)} inches wide", cues=["task_kind:figure"])
        save(store, "Commit style", ["project:current"], at=place, summary="write commit messages as short sentences")
    first = tidy(store)["widened"]
    assert [(row["title"], row["requires"]) for row in first] == [("Legend inside the plot", ["task_kind:figure"])]
    save(store, "Commit style", ["project:current"], at=PLACES[2], summary="write commit messages as short sentences")
    assert [(row["title"], row["requires"], len(row["projects"])) for row in tidy(store)["widened"]] == [("Commit style", ["user:owner"], 3)]
    assert titles(store) == {"Figure width", "Commit style"}
    store.rollback(first[0]["id"])
    assert "Legend inside the plot" in titles(store) and "Legend inside the plot" in titles(store, PLACES[1])


def test_entries_age_only_while_their_place_is_in_use(store, monkeypatch):
    kept = {name: save(store, name, ["project:current"], at=place) for name, place in zip(("Alpha rule", "Beta rule"), PLACES)}
    pinned = save(store, "Pinned", ["project:current"], pinned=True)
    store.read_start(PLACES[1], "b")

    def state(entry):
        return store.explore(ALPHA, scope="project:current")["members"] and store.db.read(
            lambda c: c.execute("SELECT state FROM nodes WHERE id = ?", (entry,)).fetchone()[0])

    def alpha_in_use():  # its scope is active, but no entry is shown
        store.db.transaction(lambda c: memory_store._activate(c, "x", [ALPHA.project_id]))

    for days, expected in ((100, "stale"), (200, "archived")):
        later(monkeypatch, days if days == 100 else 100)
        alpha_in_use()
        assert tidy(store)["aged"][expected] == 1
        assert (state(kept["Alpha rule"]), state(kept["Beta rule"]), state(pinned)) == (expected, "active", "active")
    assert "Alpha rule" not in titles(store) and store.explore(ALPHA, "alpha rule")["results"][0]["state"] == "archived"
    store.explore(ALPHA, scope=kept["Alpha rule"])
    assert "Alpha rule" in titles(store)


def test_old_session_records_go(store, monkeypatch):
    save(store, "One"), store.read_start(ALPHA, "old")
    later(monkeypatch, 40)
    store.read_start(ALPHA, "new")
    assert tidy(store)["sessions"] == 1 and not store.knows("old") and store.knows("new")


def test_purge_of_newest_change_propagates_even_without_a_history_row(store, tmp_path):
    entry = save(store, "Delete me", body="Never leave this text in the next copy.")
    assert export(store, tmp_path) == ["INDEX.md", "global.md"]
    assert back_up(store, tmp_path)
    base = store.db.read(lambda c: c.execute("SELECT updated_ms FROM nodes WHERE id = ?", (entry,)).fetchone()[0])
    old_id = store.last_change()
    store.purge(entry, base=base)
    assert store.summary()["changes"] == 0 and store.last_change() > old_id
    assert copy_due(store) and back_up(store, tmp_path) and not copy_due(store)
    assert export(store, tmp_path) == ["INDEX.md", "global.md"] and not (tmp_path / "export" / "global.md").exists()
    assert restore(tmp_path / "other", tmp_path)
    with MemoryStore(tmp_path / "other") as other:
        assert titles(other) == set() and other.summary()["changes"] == 0 and other.last_change() == store.last_change()
        save(other, "Only new content")
        assert other.last_change() > store.last_change() and other.last_change() > old_id
