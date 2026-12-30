"""The memory graph: what holds where, what a message brings up, what is refused, and undoing changes."""

from __future__ import annotations

import json
import statistics
import subprocess
import time
from pathlib import Path

import pytest

from mpclaude import memory_store
from mpclaude.memory_store import OWNER, Anchors, MemoryChanged, MemoryNotReady, MemoryRefused, MemoryStore, Source, project_root
from mpclaude.memory_text import clean_names, mentions, needs_no_lookup, private_data, terms

ALPHA, BETA = Anchors("desk", Path("/work/alpha")), Anchors("desk", Path("/work/beta"))
ELSEWHERE = Anchors("cluster", Path("/work/alpha"))


@pytest.fixture
def store(tmp_path):
    with MemoryStore(tmp_path / "state", create=True) as opened:
        yield opened


def save(store, title, requires, *, at=ALPHA, summary="", **more):
    return store.save(at, title=title, summary=summary or f"{title} it is", requires=requires, **more)["id"]


def titles(reading):
    return [row["title"] for row in reading.entries]


def test_only_setup_creates_a_store(tmp_path):
    with pytest.raises(MemoryNotReady):
        MemoryStore(tmp_path / "state")
    assert not (tmp_path / "state").exists()


def test_every_required_scope_must_hold(store):
    save(store, "Everywhere", ["user:owner"])
    save(store, "Alpha only", ["project:current"])
    save(store, "Desk only", ["machine:current"])
    save(store, "Alpha on desk", ["project:current", "machine:current"])
    save(store, "Plots", ["task_kind:figure"])
    assert set(titles(store.read_start(ALPHA, "a"))) == {"Everywhere", "Alpha only", "Desk only", "Alpha on desk"}
    assert set(titles(store.read_start(BETA, "b"))) == {"Everywhere", "Desk only"}
    assert set(titles(store.read_start(ELSEWHERE, "c"))) == {"Everywhere", "Alpha only"}
    assert store.read_start(BETA, "b").elsewhere == (("task_kind:figure", 1),)


def test_a_message_brings_up_a_kind_of_work_once_per_session(store):
    save(store, "Tight margins", ["task_kind:figure"], summary="leave no white space around plots")
    store.read_start(BETA, "s")
    assert titles(store.read_turn(BETA, "s", "帮我把误差线画细一点")) == ["Tight margins"]
    assert titles(store.read_turn(BETA, "s", "图注也改短一点")) == []
    store.read_start(BETA, "s", keep_scopes=True)  # compaction: the kind of work stays, so the entry is told again
    assert "task_kind:figure" in store.read_start(BETA, "s", keep_scopes=True).scopes
    assert "Tight margins" in titles(store.read_start(BETA, "s", keep_scopes=True))
    assert "Tight margins" not in titles(store.read_start(BETA, "s"))


@pytest.mark.parametrize("scope, prompt", [
    ("figure", "把 tide.csv 画成一张图给我看趋势"), ("figure", "这个图例挡住线了"), ("figure", "plot the loss curves"), ("cli", "写一个命令行小工具数行数"),
    ("cli", "add a --json flag to the CLI"), ("writing", "摘要再短一点"), ("experiment", "跑一组消融"), ("teaching", "给期中出一份试卷"), ("release", "发版并推送上线")])
def test_common_ways_to_ask_raise_the_right_kind_of_work(store, scope, prompt):
    save(store, "The rule", [f"task_kind:{scope}"], summary="do it this way"), save(store, "Other", ["task_kind:ui"], summary="do that")
    store.read_start(BETA, "s")
    assert titles(store.read_turn(BETA, "s", prompt)) == ["The rule"]


def test_places_and_people_come_up_only_when_the_user_names_them(store):
    save(store, "Cluster queue", ["machine:cluster"], summary="submit long jobs to the queue")
    save(store, "Plain words", ["audience:grandparents"], aliases={"audience:grandparents": ["爷爷奶奶"]})
    save(store, "Alpha rule", ["project:current"])
    store.read_start(ALPHA, "a"), store.read_start(BETA, "s")
    assert titles(store.read_turn(BETA, "s", "submit the long jobs to a queue", "I will use cluster for alpha and grandparents")) == []
    assert titles(store.read_turn(BETA, "s", "run it on cluster")) == ["Cluster queue"]
    assert titles(store.read_turn(BETA, "s", "这个是给爷爷奶奶用的")) == ["Plain words"]
    assert titles(store.read_turn(BETA, "s", "same as in alpha please")) == ["Alpha rule"]


def test_the_assistants_words_may_raise_a_topic(store):
    save(store, "Tight margins", ["task_kind:figure"], summary="crop closely")
    store.read_start(BETA, "s")
    assert titles(store.read_turn(BETA, "s", "把它再弄窄些", "I changed the matplotlib code.")) == ["Tight margins"]


def test_a_search_finds_what_a_message_would_not_bring_up(store):
    entry = save(store, "Exit codes", ["user:owner"], summary="return a non-zero exit code for wrong input", body="also from scripts")
    store.db.transaction(lambda c: c.execute("INSERT INTO session_shown SELECT 'x', id, 0 FROM nodes"))
    store.read_start(BETA, "s")
    store.db.transaction(lambda c: c.execute("DELETE FROM session_shown"))
    question = "which scripts wait for the network before they start downloading archives"
    assert store.explore(BETA, question)["results"][0]["id"] == entry and titles(store.read_turn(BETA, "s", question)) == []


def test_unrelated_messages_add_nothing(store):
    save(store, "Tight margins", ["task_kind:figure"], summary="leave no white space around plots")
    save(store, "Exit codes", ["task_kind:cli"], summary="return a non-zero exit code when the input is wrong")
    store.read_start(BETA, "s")
    for prompt in ("What is the capital of France?", "帮我查一下明天的天气", "the and with for that this", "为什么这里报错了", "ok", "继续", "/compact",
                   "<task-notification>figure done</task-notification>"):
        assert not store.read_turn(BETA, "s", prompt).entries, prompt


def test_exceptions_and_context(store):
    rule = save(store, "Answer in Chinese", ["user:owner"])
    store.add_exception(BETA, rule, "project:current")
    assert titles(store.read_start(ALPHA, "a")) == ["Answer in Chinese"] and titles(store.read_start(BETA, "b")) == []
    save(store, "Large buttons", ["audience:grandparents"], context=[["project:current", "audience:grandparents"]])
    assert "Large buttons" in titles(store.read_start(ALPHA, "a")) and "Large buttons" not in titles(store.read_start(BETA, "b"))
    with pytest.raises(ValueError, match="retire it instead"):
        store.add_exception(ALPHA, save(store, "Alpha only", ["project:current"]), "project:current")


def test_a_repeated_entry_is_replaced_and_a_near_one_is_pointed_out(store):
    first = save(store, "Figure width", ["project:current"], summary="figures are 5 inches wide")
    assert save(store, "figure width", ["project:current"], summary="figures are 6 inches wide") == first
    other = save(store, "Figure width", ["project:current"], at=BETA, summary="figures are 7 inches wide")
    assert other != first and save(store, "Figure width", ["project:current"], summary="figures are 8 inches wide") == first
    answer = store.save(ALPHA, title="Width of figures", summary="figures are 8 inches wide", requires=["project:current"])
    assert first in [near["id"] for near in answer["similar"]]
    newer = save(store, "Any width", ["project:current"], supersedes=first)
    assert titles(store.read_start(ALPHA, "a")).count("Figure width") == 0 and store.explore(ALPHA, scope=newer)["supersedes"] == [first]


def test_undo_steps_back_and_keeps_what_belongs_together(store):
    entry = save(store, "Seeds", ["project:current"], summary="use three seeds")
    save(store, "Seeds", ["project:current"], summary="use five seeds")
    newer = save(store, "Seed count", ["project:current"], summary="use ten seeds", supersedes=entry)
    store.rollback(newer)
    assert [row["summary"] for row in store.read_start(ALPHA, "a").entries] == ["use five seeds"]
    store.rollback(entry)
    assert [row["summary"] for row in store.read_start(ALPHA, "a").entries] == ["use three seeds"]
    assert store.rollback(entry)["exists"] is False and titles(store.read_start(ALPHA, "a")) == []
    with pytest.raises(ValueError, match="left to undo"):
        store.rollback(entry)
    retired = save(store, "Kept", ["user:owner"])
    store.retire(retired, source=Source("user"))
    assert titles(store.read_start(ALPHA, "a")) == []
    store.rollback(retired)
    assert titles(store.read_start(ALPHA, "a")) == ["Kept"] and store.explore(ALPHA, "kept")["results"][0]["id"] == retired


def test_undo_is_refused_when_a_partner_moved_on(store):
    old = save(store, "Old way", ["user:owner"])
    new = save(store, "New way", ["user:owner"], supersedes=old)
    save(store, "Old way", ["user:owner"], entry=old, summary="brought back by hand")
    with pytest.raises(ValueError, match="changed again later"):
        store.rollback(new)
    assert set(titles(store.read_start(ALPHA, "a"))) == {"Old way", "New way"}


@pytest.mark.parametrize("text", [
    "the token is ghp" + "_abcdefghijklmnopqrstuv", "密码是hunter2!x", "学号 A12345678 的成绩", "card 4111 1111 1111 1111", "账号：622202123456", "确诊后每天复查"])
def test_private_data_is_refused_everywhere(store, text):
    for field in ("summary", "body"):
        with pytest.raises(ValueError, match="does not store"):
            save(store, "Note", ["user:owner"], **{"summary": "fine", field: text})
    with pytest.raises(ValueError, match="does not store"):
        save(store, "Note", ["user:owner"], source=Source(quote=text))
    assert store.summary()["changes"] == 0


@pytest.mark.parametrize("change, reason", [
    ({"requires": []}, "at least one"), ({"requires": ["figure"]}, "not a scope"), ({"requires": ["project:gamma"]}, "no single known project"),
    ({"requires": ["audience:current"]}, "cannot be resolved"), ({"summary": "x" * 601}, "limit is 600"), ({"kind": "skill"}, "skill_manage"),
    ({"entry": "mem:none"}, "no entry"), ({"supersedes": "mem:none"}, "no current entry"),
    ({"requires": ["user:owner"], "excepts": ["user:owner"]}, "both require and exclude")])
def test_a_refused_change_leaves_nothing_behind(store, change, reason):
    with pytest.raises(ValueError, match=reason):
        store.save(ALPHA, **{"title": "T", "summary": "S", "requires": ["audience:newcomers"], **change})
    assert store.summary()["changes"] == 0 and store.explore(ALPHA, "newcomers")["results"] == []


def test_one_name_leads_to_one_scope(store):
    first = store.save(ALPHA, title="A", summary="a", requires=["audience:new-hires"], aliases={"audience:new-hires": ["新员工"]})
    second = store.save(ALPHA, title="B", summary="b", requires=["audience:新员工"])
    assert first["requires"] == second["requires"] == ["audience:new-hires"]
    store.read_start(BETA, "b")
    assert store.save(ALPHA, title="C", summary="c", requires=["project:beta"])["requires"] == [BETA.project_id]


def test_names_that_mean_something_else_elsewhere_are_dropped(store):
    save(store, "Cores", ["machine:cluster"], aliases={"machine:cluster": ["这台机器", "this machine", "大机器"]})
    assert store.explore(ALPHA, scope="machine:cluster")["names"] == ["cluster", "大机器"]
    paper = Anchors("desk", Path("/work/paper"))
    save(store, "Paper rule", ["project:current"], at=paper)
    store.read_start(paper, "p"), store.read_start(BETA, "b")
    assert titles(store.read_turn(BETA, "b", "I am reading a paper about whales")) == []


def test_the_start_is_bounded_and_says_what_it_left_out(store):
    for number in range(60):
        save(store, f"Rule {number}", ["user:owner"], summary="a sentence of ordinary length that says what to do " * 2)
    save(store, "Pinned", ["user:owner"], pinned=True)
    save(store, "Here", ["project:current"])
    reading = store.read_start(ALPHA, "a")
    assert titles(reading)[0] == "Pinned" and "Here" in titles(reading)[:2]
    assert sum(len(memory_store.entry_line(row)) + 1 for row in reading.entries) <= memory_store.START_CHARS
    assert reading.hidden == 62 - len(reading.entries) > 0
    save(store, "Whale songs", ["user:owner"], summary="transcribe whale songs in lower case")
    store.db.transaction(lambda c: c.execute("UPDATE nodes SET updated_ms = 0 WHERE title = 'Whale songs'"))
    assert "Whale songs" not in titles(store.read_start(ALPHA, "a"))
    assert "Whale songs" in titles(store.read_turn(ALPHA, "a", "transcribe these whale songs"))


def test_skills_follow_their_files(store):
    store.put_skills({"plots": ("Use when plotting.", ("task_kind:figure", "project:current")), "away": ("Use when away.", ())})
    store.read_start(BETA, "b")
    assert [row["title"] for row in store.read_turn(BETA, "b", "重画这张图表").skills] == ["plots"]
    assert store.put_skills({"plots": ("Use when plotting.", ("task_kind:figure",)), "away": None}) == []
    assert store.put_skills({"plots": None}) == ["skill:away"]
    assert [row["title"] for row in store.read_start(BETA, "b").skills] == ["plots"]


def test_exploring(store):
    entry = save(store, "Seeds", ["project:current"], summary="use three seeds", source=Source("agent", "s1", "三个种子"))
    save(store, "Seeds", ["project:current"], summary="use five seeds")
    shown = store.explore(ALPHA, scope=entry)
    assert shown["history"][0]["was"] == "use three seeds" and shown["requires"] == [ALPHA.project_id]
    assert [member["title"] for member in store.explore(ALPHA, scope="project:current")["members"]] == ["Seeds"]
    assert store.explore(ALPHA, "five seeds")["results"][0]["id"] == entry
    assert {row["id"] for row in store.explore(ALPHA)["scopes"]} >= {OWNER, "task_kind:figure"}
    with pytest.raises(ValueError):
        store.explore(ALPHA, scope="mem:none")


def test_worktrees_and_subfolders_are_one_project(tmp_path):
    main = tmp_path / "main"
    (main / "deep" / "er").mkdir(parents=True)
    run = lambda *command: subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", *command], check=True, capture_output=True)
    run("init", "-q"), run("commit", "-q", "--allow-empty", "-m", "x"), run("worktree", "add", "-q", str(tmp_path / "side"))
    assert project_root(main / "deep" / "er") == project_root(tmp_path / "side") == main.resolve()
    assert project_root(tmp_path) == tmp_path.resolve()


def test_a_project_keeps_its_id_under_another_home(monkeypatch, tmp_path):
    ids = set()
    for home in ("one", "two"):
        (tmp_path / home / "code" / "thing").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(tmp_path / home))
        ids.add(Anchors("m", project_root(tmp_path / home / "code" / "thing")).project_id)
    assert len(ids) == 1


def test_two_writers_wait_for_each_other(tmp_path, store):
    code = ("import sys; from pathlib import Path; from mpclaude.memory_store import *\n"
            "with MemoryStore(Path(sys.argv[1])) as s:\n"
            "    for n in range(25): s.save(Anchors('m', Path('/p')), title=f'{sys.argv[2]} {n}', summary='x', requires=['user:owner'])\n")
    import os
    import sys
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    workers = [subprocess.Popen([sys.executable, "-c", code, str(store.state), name], env=env) for name in "abc"]
    assert [worker.wait(60) for worker in workers] == [0, 0, 0]
    assert store.summary()["kinds"]["rule"] == 75


def test_reading_stays_fast_with_two_thousand_entries(store):
    def fill(conn):
        now = memory_store.now_ms()
        for number in range(2000):
            node, scope = f"mem:{number}", (OWNER if number < 400 else f"task_kind:{('figure', 'cli', 'writing', 'ui')[number % 4]}" if number < 1200 else "project:far")
            conn.execute("INSERT INTO nodes (id, kind, title, summary, valid_from, updated_ms, used_ms) VALUES (?, 'rule', ?, ?, ?, ?, ?)",
                         (node, f"Rule {number} topic{number % 97}", f"when topic{number % 97} 遇到情况{number % 89} do step {number}", now, now, now))
            conn.execute("INSERT INTO edges VALUES (?, 'REQUIRES', ?)", (node, scope))
            memory_store._index(conn, node)
    save(store, "seed", ["audience:far"])
    store.db.transaction(lambda c: memory_store._ensure_scope(c, "project:far", "far"))
    store.db.transaction(fill)
    start, turn = [], []
    for number in range(15):
        begun = time.perf_counter()
        store.read_start(BETA, f"s{number}")
        between = time.perf_counter()
        store.read_turn(BETA, f"s{number}", f"重画图表 matplotlib topic{number} 情况{number}")
        start.append(between - begun), turn.append(time.perf_counter() - between)
    print(json.dumps({"start_ms": round(statistics.median(start) * 1000, 1), "turn_ms": round(statistics.median(turn) * 1000, 1)}))
    assert statistics.median(start) < 0.15 and statistics.median(turn) < 0.15


def test_text_rules():
    assert terms("把 LoRA 的 figures 误差线画细") >= {"lora", "figure", "误差", "差线"} and not terms("the of and 的了吗 12 2026")
    assert clean_names(["Go", "这台机器", " 大  机器 ", "大 机器", "x", "cli"]) == ["大 机器", "cli"]
    assert mentions("lora", "用lora训练") and not mentions("lora", "explora") and not mentions("cli", "client") and mentions("a.b", "x a.b, y")
    assert needs_no_lookup("好的！") and needs_no_lookup(" /model") and not needs_no_lookup("好的，把图重画")
    assert private_data("时间戳 1766650000000，宽 5.5 in，诊断日志在 logs/") is None


def test_restore_reindexes_and_rejects_an_old_base_even_in_the_same_millisecond(store, monkeypatch):
    monkeypatch.setattr(memory_store, "now_ms", lambda: 100)
    entry = save(store, "Turnwheel", [OWNER], body="caliper")
    retired = store.retire(entry, base=100)
    assert retired["id"] == entry and store.explore(ALPHA, "caliper")["results"] == []
    with pytest.raises(MemoryChanged):
        store.restore(entry, base=100)
    store.restore(entry, base=101)
    assert store.explore(ALPHA, "caliper")["results"][0]["id"] == entry
    assert titles(store.read_start(ALPHA, "fresh")) == ["Turnwheel"]
    with pytest.raises(MemoryChanged):
        store.purge(entry, base=101)
    with pytest.raises(MemoryRefused, match="version"):
        store.purge(entry, base=None)


def test_purge_removes_all_entry_data_and_undo_cannot_revive_the_edge(store):
    entry = save(store, "Unwanted", [OWNER], body="remove-this-verbatim", source=Source(quote="old wording"))
    store.read_start(ALPHA, "sees-unwanted")
    newer = save(store, "Keep this", [OWNER], supersedes=entry)
    save(store, "Keep this", [OWNER], entry=newer, summary="Keep the second wording")
    base = store.db.read(lambda c: c.execute("SELECT updated_ms FROM nodes WHERE id = ?", (entry,)).fetchone()[0])
    latest = store.last_change()
    store.purge(entry, base=base)
    with pytest.raises(MemoryChanged):
        store.purge(entry, base=base)
    assert store.last_change() > latest
    for table, key in (("nodes", "id"), ("terms", "node"), ("session_shown", "node"), ("history", "target"), ("edges", "src"), ("edges", "dst")):
        assert not store.db.read(lambda c: c.execute(f"SELECT 1 FROM {table} WHERE {key} = ?", (entry,)).fetchone()), (table, key)
    assert entry not in str(store.db.read(lambda c: [tuple(row) for row in c.execute("SELECT before, after FROM history")]))
    store.rollback(newer)  # This snapshot originally had a SUPERSEDES edge to the now-missing entry.
    shown = store.explore(ALPHA, scope=newer)
    assert "supersedes" not in shown and shown["summary"] == "Keep this it is"
    store.rollback(newer)
    assert titles(store.read_start(ALPHA, "fresh")) == []
