"""The memory server as a session uses it."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mpclaude.memory_mcp import create_memory_mcp_server
from mpclaude.memory_store import MemoryStore, Source
from mptranscripts.sessions import SessionLocator
from mptranscripts.store import TranscriptStore

SKILL = "---\nname: plots\ndescription: Use when plotting.\n---\n# Plots\nSet the width.\n"


@pytest.fixture
def server(tmp_path):
    (tmp_path / "project").mkdir()
    with MemoryStore(tmp_path / "state", create=True) as store:
        store.set_meta(folder=str(tmp_path / "cloud"))
    (tmp_path / "cloud" / "skills").mkdir(parents=True)
    made = create_memory_mcp_server(tmp_path / "state", tmp_path / "project", Source("agent", "s"), transcripts=lambda: None)
    return lambda tool, **given: asyncio.run(made.call_tool(tool, given)).structured_content


def test_the_tools_and_what_they_may_do(tmp_path):
    tools = asyncio.run(create_memory_mcp_server(tmp_path, tmp_path, Source()).list_tools())
    reading = {tool.name for tool in tools if tool.annotations.read_only_hint}
    assert reading == {"memory_explore", "skills_list", "skill_view", "session_search"}
    assert {tool.name for tool in tools} - reading == {"memory_save", "memory_except", "memory_retire", "memory_rollback", "skill_manage"}
    assert all(tool.description for tool in tools)


def test_an_entry_from_saving_to_undoing(server):
    saved = server("memory_save", title="Seeds", summary="use three seeds", requires=["project:current"], cues=["task_kind:experiment"], quote="三个种子")
    assert saved["ok"] and saved["new"] and saved["cues"] == ["task_kind:experiment"]
    assert server("memory_save", title="Seeds", summary="use five seeds", requires=["project:current"])["new"] is False
    assert server("memory_explore", query="five seeds")["results"][0]["id"] == saved["id"]
    assert server("memory_except", entry=saved["id"], scope="machine:cluster")["except"] == "machine:cluster"
    assert server("memory_retire", entry=saved["id"])["title"] == "Seeds"
    assert [server("memory_rollback", target=saved["id"])["undone"] for _ in range(4)] == ["retire", "except", "save", "save"]
    assert server("memory_rollback", target=saved["id"]) == {"ok": False, "error": f"there is no change of {saved['id']} left to undo"}


def test_refusals_say_why(server, tmp_path):
    assert "does not store" in server("memory_save", title="K", summary="sk" + "-abcdefghijklmnopqrstuv", requires=["user:owner"])["error"]
    assert "not a scope" in server("memory_save", title="K", summary="x", requires=["everything"])["error"]
    assert "no index" in server("session_search", query="x")["error"]
    empty = create_memory_mcp_server(tmp_path / "none", tmp_path, Source())
    assert "not set up" in asyncio.run(empty.call_tool("memory_explore", {})).structured_content["error"] and not (tmp_path / "none").exists()


def test_a_skill_from_creating_to_undoing(server, tmp_path):
    assert server("skill_manage", action="create", name="plots", content=SKILL)["ok"]
    assert server("skills_list")["skills"] == [{"name": "plots", "description": "Use when plotting."}]
    assert server("skill_manage", action="patch", name="plots", old_string="Set the width.", new_string="Set it first.")["ok"]
    (tmp_path / "cloud" / "skills" / "plots" / "SKILL.md").write_text(SKILL)
    assert "read it first" in server("skill_manage", action="patch", name="plots", old_string="Set", new_string="Fix")["error"]
    assert server("skill_view", name="plots")["content"] == SKILL
    assert server("skill_manage", action="patch", name="plots", old_string="Set", new_string="Fix")["ok"]
    assert server("memory_rollback", target="skill:plots")["undone"] == "patch"
    assert "no skill" in server("skill_view", name="../plots")["error"]


def test_past_conversations_of_every_project(tmp_path):
    import json

    projects, assets = tmp_path / "projects", tmp_path / "assets"
    assets.mkdir()
    for number, name in enumerate(("-one", "-two")):
        (projects / name).mkdir(parents=True)
        session = f"0000000{number}-0000-4000-8000-000000000000"
        rows = [("user", f"减量 for {name}", {"promptSource": "typed"}), ("assistant", "the assistant said 减量", {})]
        (projects / name / f"{session}.jsonl").write_text("".join(json.dumps({
            "type": role, "uuid": f"{number}{at}", "sessionId": session, "timestamp": f"2026-01-0{number + 1}T00:00:0{at}Z",
            "message": {"role": role, "content": text if role == "user" else [{"type": "text", "text": text}]}, **more}) + "\n" for at, (role, text, more) in enumerate(rows)))
    MemoryStore(tmp_path / "state", create=True).close()
    made = create_memory_mcp_server(tmp_path / "state", tmp_path, Source(), transcripts=lambda: TranscriptStore(
        tmp_path / "index.sqlite3", assets.resolve(), locator=SessionLocator(projects)))

    def search(**given):
        return asyncio.run(made.call_tool("session_search", given)).structured_content

    hits = search(query="减量")["hits"]
    assert [hit["project"] for hit in hits] == ["-two", "-one"] and {hit["role"] for hit in hits} == {"user"}
    assert len(search(query="减量", everyone=True)["hits"]) == 4 and len(search(query="减量", project="-one")["hits"]) == 1
    around = search(session=hits[1]["session"], position=hits[1]["position"])["turns"]
    assert [turn["role"] for turn in around] == ["user", "assistant"] and Path(tmp_path / "index.sqlite3").is_file()
