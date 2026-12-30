"""The hooks and the review they start, run as Claude Code runs them, with a stand-in for the model."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mpclaude import memory_hooks, memory_review
from mpclaude.memory_hooks import main, run_hook, run_worker_review, upkeep
from mpclaude.memory_prompts import REVIEW_PROMPTS
from mpclaude.memory_review import MESSAGES, STEPS, cancel_review, due_review, gate, review_command, run_review, session_file
from mpclaude.memory_store import STATE_ENV, Anchors, MemoryStore, Source

SKILL = "---\nname: plots\ndescription: Use when plotting.\nscopes: [task_kind:figure]\n---\n# Plots\nSet the width.\n"
# Stands in for `claude`: reports how it was called, saves one entry as the memory server of a review would, may linger.
FAKE = """#!{python}
import json, os, shlex, subprocess, sys, time
from pathlib import Path
from mpclaude.memory_store import Anchors, MemoryStore, Source
prompt = sys.stdin.read()
given = Path(sys.argv[sys.argv.index("--resume") + 1])
settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
argv = shlex.split(settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
requested = {{"tool_name": "mcp__memory__memory_save", "tool_input": {{}}}}
checked = subprocess.run(argv, input=json.dumps(requested), capture_output=True, text=True, timeout=20, check=True)
allowed = json.loads(checked.stdout)["hookSpecificOutput"]["permissionDecision"] == "allow"
keys = ("MPCLAUDE_MEMORY_REVIEW", "CLAUDE_CODE_SUBAGENT_MODEL", "ENABLE_TOOL_SEARCH", "CLAUDE_PROJECT_DIR",
        "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET")
env = {{key: os.environ[key] for key in keys if key in os.environ}}
Path(os.environ["SEEN"]).write_text(json.dumps({{"argv": sys.argv[1:], "prompt": prompt, "env": env, "pid": os.getpid(), "given": given.read_text()}}))
if os.environ.get("LINGER"):
    time.sleep(60)
if allowed:
    with MemoryStore(Path(os.environ["MPCLAUDE_MEMORY_STATE_DIR"])) as store:
        store.save(Anchors("m", Path.cwd()), title="Learned", summary="from the work", requires=["user:owner"], source=Source("review", os.environ["MPCLAUDE_MEMORY_REVIEW"]))
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "mcp__memory__memory_save"}}]}}}}))
print("not json")
print(json.dumps({{"type": "result", "subtype": os.environ.get("SUBTYPE", "success"), "result": "Saved one." if allowed else "Nothing to save.", "usage": {{"input_tokens": 3}}}}))
sys.exit(int(os.environ.get("EXIT", "0")))
"""


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A set-up store, a project, a session file and the stand-in program."""
    for name in ("project", "cloud/skills/plots", "state"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "cloud" / "skills" / "plots" / "SKILL.md").write_text(SKILL)
    program = tmp_path / "claude"
    program.write_text(FAKE.format(python=sys.executable))
    program.chmod(0o755)
    for name, value in {STATE_ENV: str(tmp_path / "state"), "CLAUDE_CONFIG_DIR": str(tmp_path / "config"), "CLAUDE_CODE_EXECPATH": str(program), "SEEN": str(tmp_path / "seen.json"),
                        "PYTHONPATH": os.pathsep.join(sys.path)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(memory_review.REVIEW_ENV, raising=False), monkeypatch.delenv("CLAUDE_EFFORT", raising=False)
    monkeypatch.setattr(memory_hooks, "_SCRATCH", ())
    started: list[tuple[str, ...]] = []
    monkeypatch.setattr(memory_review, "start_worker", lambda _state, *arguments: started.append(arguments))
    with MemoryStore(tmp_path / "state", create=True) as store:
        store.set_meta(folder=str(tmp_path / "cloud"))

    class Place:
        root, state, project, transcript, seen = tmp_path, tmp_path / "state", tmp_path / "project", tmp_path / "session.jsonl", tmp_path / "seen.json"
        workers = started

        def hook(self, event, session="s", **more):
            text = run_hook(json.dumps({"hook_event_name": event, "session_id": session, "cwd": str(self.project), "transcript_path": str(self.transcript), **more}))
            return json.loads(text) if text else {}

        def told(self, event, **more):
            return self.hook(event, **more).get("hookSpecificOutput", {}).get("additionalContext", "")

        def save(self, title, requires, **more):
            with MemoryStore(self.state) as store:
                return store.save(Anchors.of(self.project, self.state), title=title, summary=f"{title} it is", requires=requires, **more)["id"]

        def write(self, *records):
            with open(self.transcript, "a") as handle:
                handle.writelines(json.dumps(record, separators=(",", ":")) + "\n" for record in records)  # as Claude Code writes them

    return Place()


def said(text="hello"):
    return {"type": "user", "promptSource": "typed", "message": {"role": "user", "content": text}}


def stepped(number, *tools):
    return {"type": "assistant", "message": {"id": f"m{number}", "model": "x", "content": [{"type": "text", "text": "ok"}, *({"type": "tool_use", "name": tool} for tool in tools)]}}


def test_the_start_tells_what_holds_here(place):
    place.save("Alpha rule", ["project:current"]), place.save("Tight margins", ["task_kind:figure"])
    told = place.told("SessionStart", source="startup")
    assert told.startswith("<personal-memory>") and "Alpha rule it is" in told and "- plots: Use when plotting." in told
    assert all(text in told for text in ("durable user preferences", "Never save one-off", "memory_explore", "memory_retire"))
    assert "Tight margins" not in told and "task_kind:figure (1)" in told and len(told) < 7000
    assert place.workers == [("upkeep",)]
    assert place.told("SessionStart", source="resume") == ""
    assert "Alpha rule" in place.told("SessionStart", source="compact") and "Alpha rule" in place.told("SessionStart", source="resume", session="other")


def test_a_message_adds_entries_and_skills_once(place):
    place.save("Tight margins", ["task_kind:figure"])
    place.hook("SessionStart", source="startup")
    told = place.told("UserPromptSubmit", prompt="把图表重画一下")
    assert "Tight margins it is" in told and "[skill] plots" in told
    assert place.hook("UserPromptSubmit", prompt="图注也改一下") == {}


def test_nothing_happens_without_a_store_in_a_review_or_in_scratch_folders(place, monkeypatch, tmp_path):
    place.save("Rule", ["user:owner"])
    monkeypatch.setenv(STATE_ENV, str(tmp_path / "none"))
    assert place.hook("SessionStart", source="startup") == {} and not (tmp_path / "none").exists()
    monkeypatch.setenv(STATE_ENV, str(place.state))
    monkeypatch.setenv(memory_review.REVIEW_ENV, "s")
    assert place.hook("SessionStart", source="startup") == {}
    monkeypatch.delenv(memory_review.REVIEW_ENV)
    monkeypatch.setattr(memory_hooks, "_SCRATCH", (os.path.realpath(tmp_path),))
    assert place.hook("SessionStart", source="startup") == {}


def test_a_fault_is_logged_and_never_reaches_the_session(place, monkeypatch):
    monkeypatch.setattr(MemoryStore, "read_start", lambda *_a, **_k: 1 / 0)
    assert place.hook("SessionStart", source="startup") == {} and "ZeroDivisionError" in (place.state / "errors.log").read_text()
    for text in ("", "[]", "{", '{"hook_event_name": "Stop"}'):
        assert run_hook(text) == ""
    place.write(said())
    before = sorted(place.root.rglob("*"))
    assert place.hook("Stop", session="../../escape") == {} and sorted(place.root.rglob("*")) == before


def test_pinned_entries_come_with_every_message_of_the_user(place):
    place.save("Agents first", ["user:owner"], pinned=True), place.save("Elsewhere", ["tool:none"], pinned=True), place.save("Told once", ["user:owner"])
    assert "Agents first it is" in place.told("SessionStart", source="startup")
    for prompt in ("继续", "what about the weather", "继续"):
        assert place.told("UserPromptSubmit", prompt=prompt) == "<personal-memory>\nAlways holds, also for this message: Agents first\n</personal-memory>"
    for prompt in ('<task-notification>\n<task-id>x</task-id>', 'Another Claude session sent a message:\n<agent-message from="a">Told once</agent-message>', "\n[SYSTEM NOTIFICATION - NOT USER INPUT]"):
        assert place.hook("UserPromptSubmit", prompt=prompt) == {}
    assert place.told("UserPromptSubmit", prompt="what does <agent-message> mean")


def test_distinct_message_and_step_thresholds(place):
    assert (MESSAGES, STEPS) == (20, 40)
    place.hook("SessionStart", source="startup", model="opus")
    for number in range(MESSAGES - 1):
        place.write(said(f"message {number}"), {**said("machine"), "promptSource": None},
                    {**said("side"), "isSidechain": True}, stepped(number), stepped(number))
        assert due_review(place.state, "s", place.transcript) == ""
    place.write(said("threshold"))
    assert due_review(place.state, "s", place.transcript) == "memory"
    place.write(*(stepped(100 + number) for number in range(STEPS - MESSAGES)))
    assert due_review(place.state, "s", place.transcript) == ""
    place.write(stepped(999))
    place.hook("Stop")
    turn, veto = memory_review.review_turn(place.state, "s")
    assert turn and not veto
    assert place.workers[-1] == ("review", "s", str(place.transcript), str(place.project), "skill", "--turn", turn)


def test_a_replaced_session_file_is_counted_on_from_its_end(place):
    place.hook("SessionStart", source="startup")
    place.write(*(said() for _ in range(MESSAGES - 1)))
    assert due_review(place.state, "s", place.transcript) == ""
    shorter = place.root / "shorter"
    shorter.write_text(place.transcript.read_text() + json.dumps(said("only in the new file")) + "\n")
    shorter.replace(place.transcript)
    assert due_review(place.state, "s", place.transcript) == ""
    place.write(said("threshold"))
    assert due_review(place.state, "s", place.transcript) == "memory"


def test_saving_by_itself_puts_the_review_off(place):
    place.hook("SessionStart", source="startup")
    place.write(*(said() for _ in range(MESSAGES - 1)), *(stepped(number) for number in range(STEPS - 1)))
    assert due_review(place.state, "s", place.transcript) == ""
    place.write(stepped(50, "mcp__memory__memory_save", "mcp__memory__skill_manage"), *(said() for _ in range(MESSAGES - 1)), *(stepped(60 + n) for n in range(STEPS - 1)))
    assert due_review(place.state, "s", place.transcript) == ""
    place.write(said(), stepped(99))
    assert due_review(place.state, "s", place.transcript) == "both"


def test_a_session_met_midway_is_counted_from_there(place):
    place.write(*(said() for _ in range(30)))
    assert due_review(place.state, "late", place.transcript) == ""
    place.write(*(said() for _ in range(MESSAGES - 1)))
    line = json.dumps(said("threshold")) + "\n"
    with open(place.transcript, "a") as handle:
        handle.write(line[:20])
    assert due_review(place.state, "late", place.transcript) == ""
    with open(place.transcript, "a") as handle:
        handle.write(line[20:])
    assert due_review(place.state, "late", place.transcript) == "memory"


def test_a_review_runs_in_a_hidden_fork_and_reports_back(place, monkeypatch):
    place.hook("SessionStart", source="startup", model="opus")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s"), monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "x"), monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "sub")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true"), monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(place.root / "other"))
    place.write(said("early"), {"type": "user", "uuid": "kept", "message": {"content": "still there"}})
    place.write({"type": "system", "subtype": "compact_boundary", "uuid": "b", "compactMetadata": {"preservedMessages": {"anchorUuid": "b", "uuids": ["kept"]}}}, said("late"))
    outcome = run_worker_review(place.state, "s", place.transcript, str(place.project), "both")
    assert (outcome["ended"], outcome["calls"], outcome["said"]) == ("done", ["memory_save"], "Saved one.")
    seen = json.loads(place.seen.read_text())
    argv = seen["argv"]
    assert (argv[:2], argv[3:5], argv[-2:]) == (["-p", "--resume"], ["--fork-session", "--no-session-persistence"], ["--model", "opus"])
    assert seen["given"] == "".join(place.transcript.read_text().splitlines(keepends=True)[1:]) and not Path(argv[2]).exists()
    assert "--strict-mcp-config" in argv
    mcp = json.loads(argv[argv.index("--mcp-config") + 1])
    assert list(mcp["mcpServers"]) == ["memory"] and mcp["mcpServers"]["memory"]["args"] == ["-m", "mpclaude.memory_mcp"]
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert "mpclaude.memory_hooks gate --kind both" in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--disallowedTools") + 1] == "mcp__memory__memory_rollback"
    assert settings["env"]["ENABLE_TOOL_SEARCH"] == "false" and "**Skills**" in seen["prompt"]
    assert seen["env"][memory_review.REVIEW_ENV] == "s" and seen["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sub"
    assert seen["env"]["ENABLE_TOOL_SEARCH"] == "false" and seen["env"]["CLAUDE_PROJECT_DIR"] == str(place.project)
    assert not {"CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET"} & set(seen["env"])
    assert place.hook("UserPromptSubmit", prompt="好") == {"systemMessage": "记忆：记下「Learned」"} and place.hook("UserPromptSubmit", prompt="好") == {}
    assert (place.root / "cloud" / "graph.sqlite3").is_file() and "Learned" in (place.root / "cloud" / "export" / "global.md").read_text()


def test_a_hidden_skill_fork_cannot_save_an_entry(place):
    place.write(said())
    outcome = run_worker_review(place.state, "s", place.transcript, str(place.project), "skill")
    assert (outcome["ended"], outcome["calls"], outcome["said"]) == ("done", ["memory_save"], "Nothing to save.")
    assert not session_file(place.state, "s", ".notice").exists()
    with MemoryStore(place.state) as store:
        assert store.last_change() == 0


@pytest.mark.parametrize("kind", REVIEW_PROMPTS)
def test_review_prompt_defaults_to_no_write_and_excludes_transient_material(kind):
    prompt = " ".join(REVIEW_PROMPTS[kind].split())
    assert prompt.startswith("Default to saving nothing.") and '"Nothing to save."' in prompt
    assert all(text in prompt for text in ("one-off tasks", "不要记住", "commit hash", "transient host readings", "explicit user confirmation"))
    assert "missed learning opportunity" not in prompt and "Be ACTIVE" not in prompt
    if kind != "memory":
        assert "this review never creates or deletes a skill" in prompt
        assert "concise and domain-general" in prompt and "proven" in prompt
    if kind != "skill":
        assert "memory_explore" in prompt and "memory_retire" in prompt


def test_the_review_thinks_as_hard_as_the_session(place, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "xhigh")
    assert review_command("s", "", "memory")[-2:] == ["--effort", "xhigh"]
    monkeypatch.setenv("CLAUDE_EFFORT", "$(rm)")
    assert "--effort" not in review_command("s", "", "memory")


def test_the_long_context_of_a_session_survives(place):
    (place.root / "config").mkdir()
    (place.root / "config" / "settings.json").write_text('{"model": "deep[1M]"}')
    assert review_command("s", "deep", "memory")[-2:] == ["--model", "deep[1M]"] and "--model" not in review_command("s", "", "memory")
    assert review_command("s", "quick", "memory")[-2:] == ["--model", "quick"]
    (place.root / "config" / "settings.json").write_text('{"model": "opus", "env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "deep[1m]", "ANTHROPIC_MODEL": "quick"}}')
    assert review_command("s", "deep", "memory")[-1] == "deep[1m]" and review_command("s", "quick", "memory")[-1] == "quick"


def test_a_killed_review_leaves_no_copy_for_good(place):
    left, fresh = place.state / "review-old", place.state / "review-new"
    left.mkdir(), fresh.mkdir(), (left / "x.jsonl").write_text("{}")
    os.utime(left, (0, 0))
    memory_review.trim_logs(place.state)
    assert not left.exists() and fresh.is_dir()


@pytest.mark.parametrize("settings, ended", [({"EXIT": "1"}, "failed"), ({"SUBTYPE": "error_max_turns"}, "error_max_turns")])
def test_a_failed_review_is_logged_once(place, monkeypatch, settings, ended):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    place.write(said())
    outcome = run_review(place.state, "s", place.transcript, str(place.project), "memory")
    assert outcome["ended"] in (ended, "success") and outcome["ended"] != "done"
    assert len((place.state / "reviews.jsonl").read_text().splitlines()) == 1


def test_a_direct_veto_ends_a_running_review_within_two_seconds(place):
    place.hook("SessionStart", source="startup")
    assert not cancel_review(place.state, "s")
    environment = {**os.environ, "LINGER": "1"}
    place.write(said())
    worker = subprocess.Popen([sys.executable, "-m", "mpclaude.memory_hooks", "review", "s", str(place.transcript), str(place.project), "memory"], env=environment, stdout=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while not (place.seen.is_file() and place.seen.read_text().endswith("}")) and time.monotonic() < deadline:
            time.sleep(0.05)
        fork = json.loads(place.seen.read_text())["pid"]
        assert run_review(place.state, "s", place.transcript, str(place.project), "memory")["ended"] == "busy"
        begun = time.monotonic()
        assert "Do not save" in place.told("UserPromptSubmit", prompt="别记住这件事。")
        assert time.monotonic() - begun < 2.5
        place.write(*(stepped(number) for number in range(STEPS)))
        place.hook("Stop")
        assert not any(command[0] == "review" for command in place.workers)
        assert worker.wait(5) == 0
        with pytest.raises(ProcessLookupError):
            os.kill(fork, 0)
    finally:
        if worker.poll() is None:
            worker.send_signal(signal.SIGKILL)
    last = json.loads((place.state / "reviews.jsonl").read_text().splitlines()[-1])
    assert last["ended"] == "cancelled" and not session_file(place.state, "s", ".notice").exists()
    with MemoryStore(place.state) as store:
        assert store.summary()["kinds"].get("rule") is None


@pytest.mark.parametrize("prompt", ("不要记住", "别记住这件事。", "这次，不用记住。", "不要记住这次的内容。",
                                    "Don't remember.", "Please, don’t remember this conversation.", "Do not remember this task."))
def test_a_direct_short_veto_skips_one_turn(place, prompt):
    place.hook("SessionStart", source="startup")
    stale_turn, _ = memory_review.review_turn(place.state, "s")
    assert "Do not save" in place.told("UserPromptSubmit", prompt=prompt)
    place.write(said(prompt), *(stepped(number) for number in range(STEPS)))
    place.hook("Stop"), place.hook("Stop")  # A repeated Stop does not consume the veto.
    assert all(command[0] == "upkeep" for command in place.workers)
    assert run_review(place.state, "s", place.transcript, str(place.project), "skill", turn=stale_turn)["ended"] == "cancelled"
    assert not place.seen.exists()
    place.hook("UserPromptSubmit", prompt="The next task.")
    place.hook("Stop")  # Do not replay the skipped turn on resumption.
    assert all(command[0] == "upkeep" for command in place.workers)
    place.write(*(stepped(number + STEPS) for number in range(STEPS)))
    place.hook("Stop")
    assert place.workers[-1][0] == "review"


@pytest.mark.parametrize("prompt", ("What does don't remember mean?", "Don't save it.", "`不要记住`", "“别记住”",
                                    "日志：不要记住", "INFO:\nDo not remember", "```text\n不要记住\n```",
                                    "[SYSTEM NOTIFICATION] 不用记住"))
def test_a_quoted_or_logged_phrase_does_not_veto_review(place, prompt):
    place.hook("SessionStart", source="startup")
    assert "Do not save" not in place.told("UserPromptSubmit", prompt=prompt)
    place.write(*(stepped(number) for number in range(STEPS)))
    place.hook("Stop")
    assert place.workers[-1][0] == "review"


def test_a_stale_job_cannot_start_after_a_new_ordinary_turn(place):
    place.hook("SessionStart", source="startup")
    old, _ = memory_review.review_turn(place.state, "s")
    place.hook("UserPromptSubmit", prompt="A new task")
    place.write(said("A new task"))
    assert run_review(place.state, "s", place.transcript, str(place.project), "memory", turn=old)["ended"] == "cancelled"
    assert not place.seen.exists()


def test_pausing_review_leaves_injection_upkeep_and_manual_memory_working(place):
    assert memory_review.configure_auto_review(place.state, False)
    place.save("Old rule", ["user:owner"], pinned=True)
    assert "Old rule" in place.told("SessionStart", source="startup")
    assert "Old rule" in place.told("UserPromptSubmit", prompt="Continue.")
    place.write(*(stepped(number) for number in range(STEPS)))
    place.hook("Stop")
    assert place.workers[-1] == ("upkeep",) and all(command[0] != "review" for command in place.workers)
    assert run_review(place.state, "s", place.transcript, str(place.project), "skill")["ended"] == "paused"
    assert not place.seen.exists()
    entry = place.save("Manual rule", ["user:owner"])
    with MemoryStore(place.state) as store:
        anchors = Anchors.of(place.project, place.state)
        assert entry in {row["id"] for row in store.explore(anchors, "Manual rule")["results"]}
        store.retire(entry, source=Source("user"))
        assert entry not in {row["id"] for row in store.explore(anchors, "Manual rule")["results"]}
    assert memory_review.configure_auto_review(place.state, True)
    place.workers.clear()
    place.hook("Stop")
    assert all(command[0] != "review" for command in place.workers)
    place.write(*(stepped(STEPS + number) for number in range(STEPS)))
    place.hook("Stop")
    assert place.workers[-1][0] == "review"


def test_a_pause_installed_during_copy_prevents_a_fork(place, monkeypatch):
    place.write(said())
    copy = memory_review.live_copy

    def copy_then_pause(transcript, folder):
        result = copy(transcript, folder)
        memory_review.configure_auto_review(place.state, False)
        return result

    monkeypatch.setattr(memory_review, "live_copy", copy_then_pause)
    assert run_review(place.state, "s", place.transcript, str(place.project), "skill")["ended"] == "paused"
    assert not place.seen.exists()


def test_a_malformed_pause_setting_fails_closed_and_can_be_reapplied(place):
    place.hook("SessionStart", source="startup")
    configuration = place.state / "auto-review.json"
    configuration.write_text('{"enabled": "false"}')
    place.write(*(stepped(number) for number in range(STEPS)))
    place.hook("Stop")
    assert all(command[0] == "upkeep" for command in place.workers)
    assert "auto-review paused" in (place.state / "errors.log").read_text()
    assert memory_review.configure_auto_review(place.state, True, dry_run=True)
    assert configuration.read_text() == '{"enabled": "false"}'
    assert memory_review.configure_auto_review(place.state, True)
    assert memory_review.auto_review_enabled(place.state)


def test_an_old_lock_file_kills_nobody(place):
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lock = session_file(place.state, "s", ".review")
        lock.parent.mkdir(exist_ok=True)
        lock.write_text(str(victim.pid))
        assert not cancel_review(place.state, "s") and victim.poll() is None
    finally:
        victim.kill(), victim.wait()


@pytest.mark.parametrize("kind", ("memory", "skill", "both", "", "unknown"))
def test_tool_gate_is_least_privilege(kind):
    reads = {"memory_explore", "session_search"}
    memory = {"memory_save", "memory_except", "memory_retire"}
    skills = {"skills_list", "skill_view", "skill_manage"}
    expected = {"memory": reads | memory, "skill": reads | skills, "both": reads | memory | skills}.get(kind, set())
    tools = {f"mcp__memory__{name}" for name in reads | memory | skills | {"memory_rollback"}}
    tools |= {"ToolSearch", "Bash", "mcp__memory2__memory_save", "memory_save", ""}
    allowed = {tool for tool in tools
               if gate({"tool_name": tool, "tool_input": {"action": "patch"}}, kind=kind)["hookSpecificOutput"]["permissionDecision"] == "allow"}
    assert allowed == {f"mcp__memory__{name}" for name in expected}


@pytest.mark.parametrize("kind", ("skill", "both"))
@pytest.mark.parametrize("given, decision", [({"action": action}, "allow") for action in ("patch", "write_file", "remove_file")] + [
    ({"action": "delete"}, "deny"), ({"action": "create"}, "deny"), ({"action": ["delete"]}, "deny"), ({}, "deny"), (None, "deny"),
])
def test_skill_review_allows_only_edits_to_existing_skills(kind, given, decision):
    payload = {"tool_name": "mcp__memory__skill_manage", "tool_input": given}
    assert gate(payload, kind=kind)["hookSpecificOutput"]["permissionDecision"] == decision


@pytest.mark.parametrize("kind, expected", [("memory", "allow"), ("both", "allow"), ("skill", "deny"), ("", "deny"), ("unknown", "deny")])
def test_the_gate_command_uses_its_trusted_kind(place, kind, expected):
    if kind in REVIEW_PROMPTS:
        argv = review_command("s", "", kind)
        command = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    else:
        command = f'"{sys.executable}" -m mpclaude.memory_hooks gate --kind "{kind}"'
    done = subprocess.run(command, shell=True, input='{"tool_name": "mcp__memory__memory_save", "kind": "both"}',
                          capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == expected


def test_the_gate_command_fails_closed_on_non_object_input(monkeypatch, capsys):
    import io

    for text in ("", "[1]", "null"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        assert main(["gate", "--kind", "both"]) == 0
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_upkeep_runs_alone_and_notes_a_failed_copy(place):
    place.save("Rule", ["user:owner"])
    assert upkeep(place.state)["copied"] is True
    (place.root / "cloud" / "graph.sqlite3").write_bytes(b"damaged" * 900)
    place.save("Rule two", ["user:owner"])
    assert "damaged" in upkeep(place.state)["error"] and "copy:" in (place.state / "errors.log").read_text()
    with memory_hooks.file_lock(place.state / ".upkeep.lock"):
        assert upkeep(place.state) == {"busy": True}


def test_the_command_line_looks_and_corrects(place, capsys, monkeypatch):
    entry = place.save("Rule", ["user:owner"])
    for command, expected in ((["search", "rule"], entry), (["show", entry], "Rule it is"), (["retire", entry], "Rule"), (["undo", entry], "retire"), (["status"], "reviews")):
        assert main(command) == 0 and expected in capsys.readouterr().out
    assert main(["show", "mem:none"]) == 1 and "mem:none" in capsys.readouterr().err
    monkeypatch.setenv(STATE_ENV, str(place.root / "none"))
    assert main(["status"]) == 1 and "not set up" in capsys.readouterr().err
