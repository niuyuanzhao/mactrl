"""What the workspace page can see and change."""

from __future__ import annotations

from pathlib import Path

import pytest

from mpclaude.memory_panel import CHANGES, call
from mpclaude.memory_store import DB_NAME, MACHINE_FILE, Anchors, MemoryChanged, MemoryRefused, MemoryStore, Source
from mpclaude.memory_sync import MemoryConflict, back_up, lineage

ALPHA = Anchors("desk", Path("/work/alpha"))
SKILL = "---\nname: plots\ndescription: Use when plotting.\nscopes: [task_kind:figure]\n---\n# Plots\nSet the width.\n"


@pytest.fixture
def page(tmp_path):
    state = tmp_path / "state"
    with MemoryStore(state, create=True) as store:
        store.set_meta(folder=str(tmp_path / "cloud"))
        store.read_start(ALPHA, "s")
        store.save(ALPHA, title="Seeds", summary="use three seeds", body="why", requires=["project:current"], source=Source("agent", "s", "三个种子"))
    (state / MACHINE_FILE).write_text("desk\n")
    (tmp_path / "cloud" / "skills").mkdir(parents=True)

    def ask(operation, **given):
        return call(operation, given, state=state)

    ask.state, ask.cloud = state, tmp_path / "cloud"
    return ask


def only(answer):
    (entry,) = answer["entries"]
    return entry


def undo_ref(change):
    return {key: change[key] for key in ("id", "token")}


def edited(entry, **changes):
    return {"id": entry["id"], "base": entry["updated"], "title": entry["title"], "summary": entry["summary"], "requires": entry["requires"], **changes}


def test_without_a_store_the_page_says_so(tmp_path):
    assert call("overview", state=tmp_path / "none") == {"ready": False} and not (tmp_path / "none").exists()


def test_the_overview_names_everything(page):
    shown = page("overview")
    entry = only(shown)
    assert entry["requires"] == [ALPHA.project_id] and entry["more"] and not entry["pinned"]
    labels = {scope["id"]: scope for scope in shown["scopes"]}
    assert labels[ALPHA.project_id]["label"] == "alpha" and labels["machine:desk"]["here"] and labels["task_kind:figure"]["label"] == "画图"
    assert [(change["action"], change["by"], change["can_undo"]) for change in shown["changes"]] == [("save", "agent", True)]
    item = page("item", id=entry["id"])
    assert (item["body"], item["quote"], item["from"]) == ("why", "三个种子", "alpha")


def test_an_edit_is_kept_copied_and_keeps_where_the_entry_came_from(page):
    entry = only(page("overview"))
    shown = page("save", **edited(entry, summary="use five seeds", requires=["task_kind:experiment"], excepts=[ALPHA.project_id], pinned=True, body="new"))
    entry = only(shown)
    assert (entry["summary"], entry["requires"], entry["excepts"], entry["pinned"]) == ("use five seeds", ["task_kind:experiment"], [ALPHA.project_id], True)
    item = page("item", id=entry["id"])
    assert item["quote"] == "三个种子" and item["from"] == "alpha" and item["history"][0]["by"] == "user" and item["history"][0]["before"] == "use three seeds"
    assert (page.cloud / DB_NAME).is_file() and "use five seeds" in (page.cloud / "export" / "task_kind-experiment.md").read_text() and not shown["copy"]["waiting"]


def test_an_edit_of_an_old_view_changes_nothing(page):
    entry = only(page("overview"))
    page("save", **edited(entry, summary="use five seeds"))
    for operation, given in (("save", edited(entry, summary="use nine seeds")), ("retire", {"id": entry["id"], "base": entry["updated"]})):
        with pytest.raises(MemoryChanged):
            page(operation, **given)
    assert only(page("overview"))["summary"] == "use five seeds"


def test_ending_and_bringing_back(page):
    entry = only(page("overview"))
    shown = page("retire", id=entry["id"], base=entry["updated"])
    assert shown["entries"] == [] and shown["changes"][0]["ended"] and shown["changes"][0]["can_undo"] and not shown["changes"][1]["can_undo"]
    assert only(page("undo", **undo_ref(shown["changes"][0])))["title"] == "Seeds"
    assert [change["can_undo"] for change in page("overview")["changes"]] == [False, False, True]


def test_new_entries_and_new_scopes(page):
    shown = page("save", title="Plain words", summary="explain without jargon", requires=["audience:爷爷奶奶"])
    assert {entry["title"] for entry in shown["entries"]} == {"Seeds", "Plain words"} and "audience:爷爷奶奶" in {scope["id"] for scope in shown["scopes"]}


@pytest.mark.parametrize("given, code", [
    ({"summary": "sk" + "-abcdefghijklmnopqrstuv"}, "private"), ({"summary": "x" * 601}, "too_long"), ({"requires": []}, "no_scope"),
    ({"requires": ["everything"]}, "bad_scope"), ({"title": " "}, "missing"), ({"excepts": ["user:owner"], "requires": ["user:owner"]}, "both")])
def test_refusals_carry_a_code(page, given, code):
    with pytest.raises(MemoryRefused) as refused:
        page("save", **edited(only(page("overview")), **given))
    assert refused.value.code == code
    for wrong in ({"requires": "user:owner"}, {"base": "1"}):
        with pytest.raises(ValueError):
            page("save", **edited(only(page("overview")), **wrong))


def test_the_names_of_a_scope(page):
    scope = next(scope for scope in page("overview")["scopes"] if scope["id"] == "task_kind:figure")
    shown = page("names", id=scope["id"], names=["画图", "这个", "示意图"], base=scope["updated"])
    assert next(row for row in shown["scopes"] if row["id"] == scope["id"])["names"] == ["画图", "示意图"]
    with MemoryStore(page.state) as store:
        store.save(ALPHA, title="Rule", summary="do so", requires=["task_kind:figure"])
        assert store.read_turn(ALPHA, "s", "做个示意图").entries and not store.read_turn(ALPHA, "t", "plot it with matplotlib").entries
    with pytest.raises(MemoryChanged):
        page("names", id=scope["id"], names=["x图"], base=scope["updated"])
    with pytest.raises(ValueError):
        page("names", id="user:owner", names=["我"])


def test_skills_by_hand(page):
    shown = page("skill", action="create", name="plots", content=SKILL)
    assert [(skill["name"], skill["cues"]) for skill in shown["skills"]] == [("plots", ["task_kind:figure"])]
    item = page("item", id="skill:plots")
    previous = page("skill", name="plots", content=SKILL + "2. Then the height.\n", base=item["base"])["changes"][0]
    with pytest.raises(MemoryChanged):
        page("skill", name="plots", content=SKILL, base=item["base"])
    with MemoryStore(page.state) as store:
        store.log_file("x", "other", None, None, Source())
    (page.cloud / "skills" / "plots" / "references").mkdir()
    (page.cloud / "skills" / "plots" / "references" / "a.md").write_text("one")
    note = page("item", id="skill:plots", file="references/a.md")
    assert note["files"] == ["references/a.md"] and note["content"] == "one"
    shown = page("skill", name="plots", file="references/a.md", content="two", base=note["base"])
    assert (shown["changes"][0]["target"], shown["changes"][0]["file"], shown["changes"][0]["can_undo"]) == ("skill:plots", "references/a.md", True)
    assert [c["id"] for c in shown["changes"] if c["target"] == "skill:plots" and c["can_undo"]] == [shown["changes"][0]["id"]]
    with pytest.raises(MemoryChanged):
        page("undo", **undo_ref(previous))
    assert page("item", id="skill:plots", file="references/a.md")["content"] == "two"
    page("undo", **undo_ref(shown["changes"][0]))
    assert page("item", id="skill:plots", file="references/a.md")["content"] == "one"
    skill = page("overview")["skills"][0]
    retired = page("skill", action="retire", name="plots", base=skill["base"])
    assert retired["skills"] == []
    assert [skill["name"] for skill in page("undo", **undo_ref(retired["changes"][0]))["skills"]] == ["plots"]


def test_skill_files_edited_outside_are_shown(page):
    folder = page.cloud / "skills" / "plots"
    folder.mkdir()
    (folder / "SKILL.md").write_text(SKILL.replace("task_kind:figure", "'task_kind:', tool:current, task_kind:figure"))
    assert [(skill["name"], skill["cues"]) for skill in page("overview")["skills"]] == [("plots", ["task_kind:figure"])]
    (folder / "SKILL.md").write_text(SKILL.replace("Use when plotting.", "Use when drawing."))
    assert page("overview")["skills"][0]["description"] == "Use when drawing."
    (page.cloud / "skills").rename(page.cloud / "away")
    assert [skill["name"] for skill in page("overview")["skills"]] == ["plots"]


def test_a_conflict_is_settled_either_way_and_nothing_is_lost(page, tmp_path):
    with MemoryStore(tmp_path / "other", create=True) as other:
        other.save(ALPHA, title="From elsewhere", summary="x", requires=["user:owner"])
        back_up(other, page.cloud, force=True)
        theirs = other.meta("store_id")
    with MemoryStore(page.state) as store, pytest.raises(MemoryConflict):
        ours = store.meta("store_id")
        back_up(store, page.cloud)
    assert page("overview")["copy"]["blocked"]
    shown = page("settle", keep="local")
    assert not shown["copy"]["blocked"] and lineage((page.cloud / DB_NAME).read_bytes())[0] == ours
    (aside,) = page.cloud.glob("set-aside-*.sqlite3")
    assert lineage(aside.read_bytes())[0] == theirs
    aside.replace(page.cloud / DB_NAME)
    shown = page("settle", keep="copy")
    assert only(shown)["title"] == "From elsewhere" and not shown["copy"]["blocked"] and len(list(page.state.glob("set-aside-*.sqlite3"))) == 1
    shown = page("save", **edited(only(shown), summary="edited here"))
    assert not shown["copy"]["blocked"] and lineage((page.cloud / DB_NAME).read_bytes())[0] == theirs
    with pytest.raises(ValueError):
        page("settle", keep="both")


def test_retired_items_and_archives_are_not_limited_by_recent_history(page):
    entry = only(page("overview"))
    assert "why" in entry["search_text"] and "三个种子" in entry["search_text"]
    retired = page("retire", id=entry["id"], base=entry["updated"])
    skill = page("skill", action="create", name="plots", content=SKILL)["skills"][0]
    page("skill", action="retire", name=skill["name"], base=skill["base"])
    with MemoryStore(page.state) as store:
        for n in range(CHANGES + 1):
            store.save(ALPHA, title=f"Entry {n}", summary="later", requires=["user:owner"])
    seen = page("overview")
    assert not any(c["target"] in (entry["id"], "skill:plots") for c in seen["changes"])
    assert [e["id"] for e in seen["retired"]] == [entry["id"]]
    assert page("item", id=entry["id"])["body"] == "why"
    assert page("overview")["retired"] == seen["retired"]
    with pytest.raises(MemoryChanged):
        page("restore", id=entry["id"], base=entry["updated"])
    updated = retired["retired"][0]["updated"]
    restored = page("restore", id=entry["id"], base=updated)
    assert restored["retired"] == [] and restored["changes"][0]["action"] == "restore"
    with pytest.raises(MemoryChanged):
        page("undo", **undo_ref(retired["changes"][0]))
    with pytest.raises(MemoryChanged):
        page("purge", id=entry["id"], base=updated)
    current = next(e for e in restored["entries"] if e["id"] == entry["id"])
    with pytest.raises(MemoryRefused, match="exactly one"):
        page("purge", id=current["id"], name="plots", base=current["updated"])
    purged = page("purge", id=current["id"], base=current["updated"])
    assert not any(c["target"] == entry["id"] for c in purged["changes"])
    archived = seen["archived_skills"][0]
    restored = page("restore", handle=archived["handle"], base=archived["base"])
    assert restored["archived_skills"] == [] and [s["name"] for s in restored["skills"]] == ["plots"]
    with pytest.raises(MemoryRefused, match="action"):
        page("skill", action="unknown", name="plots", base=page("item", id="skill:plots")["base"], content=SKILL + "No.\n")
    assert page("item", id="skill:plots")["content"] == SKILL


def test_undo_never_crosses_to_a_different_backup_with_reused_numbers(page, tmp_path):
    old = page("overview")["changes"][0]
    with MemoryStore(tmp_path / "different-store", create=True) as store:
        store.save(ALPHA, title="Unrelated", summary="Keep it", requires=["user:owner"])
        back_up(store, page.cloud, force=True)
    current = page("settle", keep="copy")["changes"][0]
    assert old["id"] == current["id"] and old["token"] != current["token"]
    with pytest.raises(MemoryChanged):
        page("undo", **undo_ref(old))
    assert only(page("overview"))["title"] == "Unrelated"
