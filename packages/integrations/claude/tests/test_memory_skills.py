"""Skill files: reading before changing, staying inside the skill, keeping old text, and undoing."""

from __future__ import annotations

import pytest

from mpclaude.memory_skills import SkillLibrary
from mpclaude.memory_store import MemoryStore, Source

TEXT = "---\nname: plots\ndescription: Use when plotting. Keeps plots alike.\nscopes: [task_kind:figure]\n---\n# Plots\n1. Set the width.\n"
AGENT = Source("agent", "s")


@pytest.fixture
def setup(tmp_path):
    with MemoryStore(tmp_path / "state", create=True) as store:
        library = SkillLibrary(tmp_path / "skills")
        library.root.mkdir()
        library.change(store, "create", "plots", AGENT, {"content": TEXT})
        yield store, library


def change(setup, action, *, library=None, **fields):
    return (library or setup[1]).change(setup[0], action, "plots", AGENT, fields)


def test_a_new_skill_is_known_with_its_scopes(setup):
    store, library = setup
    assert library.index() == {"plots": ("Use when plotting. Keeps plots alike.", ("task_kind:figure",))}
    node = store.db.read(lambda c: c.execute("SELECT dst FROM edges WHERE src = 'skill:plots' AND rel = 'CUE'").fetchone())
    assert node[0] == "task_kind:figure"
    with pytest.raises(ValueError, match="exists"):
        change(setup, "create", content=TEXT)


def test_changing_needs_a_current_view(setup):
    fresh = SkillLibrary(setup[1].root)
    edit = {"old_string": "Set the width.", "new_string": "Set the width first."}
    with pytest.raises(ValueError, match="read it first"):
        change(setup, "patch", library=fresh, **edit)
    fresh.view("plots")
    file = fresh.root / "plots" / "SKILL.md"
    file.write_text(TEXT + "2. A line somebody added.\n")
    with pytest.raises(ValueError, match="read it first"):
        change(setup, "patch", library=fresh, **edit)
    with pytest.raises(ValueError, match="read it first"):
        change(setup, "patch", library=fresh, content=TEXT)
    fresh.view("plots")
    change(setup, "patch", library=fresh, **edit)
    assert "width first" in file.read_text() and "somebody added" in file.read_text()


def test_a_patch_must_be_unambiguous(setup):
    with pytest.raises(ValueError, match="0 times"):
        change(setup, "patch", old_string="nothing", new_string="x")
    with pytest.raises(ValueError, match="2 times"):
        change(setup, "patch", old_string="plots", new_string="x")


def test_supporting_files(setup):
    change(setup, "write_file", file_path="references/colours.md", file_content="blue")
    fresh = SkillLibrary(setup[1].root)
    assert fresh.view("plots")["files"] == ["references/colours.md"]
    with pytest.raises(ValueError, match="file_path='references/colours.md'"):
        change(setup, "write_file", library=fresh, file_path="references/colours.md", file_content="red")
    fresh.view("plots", "references/colours.md")
    change(setup, "write_file", library=fresh, file_path="references/colours.md", file_content="red")
    change(setup, "remove_file", library=fresh, file_path="references/colours.md")
    assert fresh.view("plots")["files"] == []


@pytest.mark.parametrize("path", ["../other/SKILL.md", "/etc/passwd", "references/../../x.md", "notes.md", "references", "references/.hidden", "link/x.md", "scripts/out/x"])
def test_files_stay_inside_the_skill(setup, path, tmp_path):
    folder = setup[1].root / "plots"
    (tmp_path / "outside").mkdir()
    (folder / "scripts").mkdir()
    (folder / "scripts" / "out").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError):
        change(setup, "write_file", file_path=path, file_content="x")
    assert list((tmp_path / "outside").iterdir()) == []


@pytest.mark.parametrize("text, reason", [
    ("# no head", "frontmatter"), ("---\nname: a\n---\nbody", "name and description"), ("---\nname: a\ndescription: b\n---\n  \n", "instructions"),
    ("---\nname: [\n---\nx", "YAML"), (TEXT + "key sk" + "-abcdefghijklmnopqrstuv", "does not store"), (TEXT + "x" * 100_001, "limit"),
    (TEXT.replace("[task_kind:figure]", "figure"), "scopes is a list")])
def test_unusable_text_is_refused(setup, text, reason):
    with pytest.raises(ValueError, match=reason):
        change(setup, "patch", content=text)
    with pytest.raises(ValueError, match=reason):
        setup[1].change(setup[0], "create", "other", AGENT, {"content": text})
    assert not (setup[1].root / "other").exists() and setup[1].view("plots")["content"] == TEXT


def test_undo_steps_back_through_the_files(setup):
    store, library = setup
    change(setup, "write_file", file_path="scripts/run.sh", file_content="echo 1")
    change(setup, "patch", old_string="Set the width.", new_string="Pick a colour.")
    assert library.rollback(store, "plots", AGENT) == {"name": "plots", "undone": "patch", "file": "SKILL.md"}
    assert library.view("plots")["content"] == TEXT
    library.rollback(store, "plots", AGENT)
    assert library.view("plots")["files"] == []
    library.rollback(store, "plots", AGENT)
    assert library.index() == {} and [path.name[:5] for path in (library.root / ".archive").iterdir()] == ["plots"]
    with pytest.raises(ValueError, match="left to undo"):
        library.rollback(store, "plots", AGENT)


def test_undo_never_overwrites_an_edit_by_hand(setup):
    store, library = setup
    change(setup, "patch", old_string="Set the width.", new_string="Pick a colour.")
    (library.root / "plots" / "SKILL.md").write_text(TEXT + "by hand\n")
    with pytest.raises(ValueError, match="outside memory"):
        library.rollback(store, "plots", AGENT)


def test_a_deleted_skill_comes_back(setup):
    store, library = setup
    change(setup, "delete")
    assert library.index() == {} and store.db.read(lambda c: c.execute("SELECT valid_until FROM nodes WHERE id = 'skill:plots'").fetchone()[0])
    library.rollback(store, "plots", AGENT)
    assert library.view("plots")["content"] == TEXT


def test_an_unreadable_or_missing_folder_retires_nothing(setup):
    store, library = setup
    (library.root / "plots" / "SKILL.md").write_text("broken")
    assert library.index() == {"plots": None} and library.sync(store) == []
    library.root.rename(library.root.with_name("gone"))
    assert library.sync(store) == []
    assert store.db.read(lambda c: c.execute("SELECT valid_until FROM nodes WHERE id = 'skill:plots'").fetchone()[0]) is None
