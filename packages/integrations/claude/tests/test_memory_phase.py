"""Installing, restoring and removing personal memory."""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from test_claude_mcp_cli import FAKE_CLAUDE

from mpclaude import claude_profile, claude_setup, memory_review, phases
from mpclaude.memory_store import DB_NAME, MACHINE_FILE, STATE_ENV, Anchors, MemoryStore

HOOKS = {"SessionStart", "UserPromptSubmit", "Stop"}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A home folder with a stand-in for `claude mcp`, settings that name a memory folder, and pins kept in a dict."""
    for name in ("home/.claude", "bin", "profile"):
        (tmp_path / name).mkdir(parents=True)
    program = tmp_path / "bin" / "claude"
    program.write_text(FAKE_CLAUDE.format(python=sys.executable))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "calls.log").write_text("")
    for name, value in {"HOME": str(tmp_path / "home"), "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", STATE_ENV: str(tmp_path / "state"),
                        "FAKE_CLAUDE_LOG": str(tmp_path / "calls.log"), "MPCLAUDE_SETTINGS": str(tmp_path / "profile" / "integration.yaml")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    pins: dict = {}
    monkeypatch.setattr(phases.knowledge_location, "get_pin", pins.get)
    monkeypatch.setattr(phases.knowledge_location, "set_pin", lambda path: pins.__setitem__(path, phases.knowledge_location.PIN_VALUE))

    class Machine:
        root, state, cloud, pinned = tmp_path, tmp_path / "state", tmp_path / "memory", pins
        settings, registry = tmp_path / "home" / ".claude" / "settings.json", tmp_path / "home" / ".claude.json"

        def configure(self, text="memory_dir: ../memory\n"):
            (tmp_path / "profile" / "integration.yaml").write_text(text)

        def run(self, **more):
            return phases.run_memory_phase(None, **{"dry_run": False, **more})

        def servers(self):
            return json.loads(self.registry.read_text())["mcpServers"] if self.registry.exists() else {}

        def hooks(self):
            found = json.loads(self.settings.read_text()).get("hooks", {}) if self.settings.exists() else {}
            return {event for event, groups in found.items() if "mpclaude-memory hook" in json.dumps(groups)}

    made = Machine()
    made.configure()
    return made


def remember(machine):
    with MemoryStore(machine.state) as store:
        store.save(Anchors("m", machine.root), title="Rule", summary="kept", requires=["user:owner"])


def test_setup_installs_once_and_a_dry_run_touches_nothing(machine):
    planned = machine.run(dry_run=True)
    assert planned["status"] == "changed" and len(planned["actions"]) == 3 and not machine.state.exists() and not machine.cloud.exists()
    assert not machine.settings.exists() and not machine.registry.exists()
    assert machine.run()["status"] == "changed" and machine.run() == {**machine.run(), "status": "ok", "actions": []}
    assert machine.hooks() == HOOKS and machine.servers()["memory"]["command"] == "mpclaude-memory-mcp"
    assert json.loads(machine.settings.read_text())["permissions"]["allow"] == ["mcp__memory__*"]
    assert (machine.cloud / "skills").is_dir() and machine.cloud in machine.pinned and (machine.state / MACHINE_FILE).read_text().strip()
    assert not (machine.cloud / DB_NAME).exists()  # nothing was remembered, so there is nothing to copy


def test_auto_review_setting_applies_locally_without_removing_memory(machine, monkeypatch):
    machine.configure("memory_dir: ../memory\nmemory_auto_review: false\n")
    assert "would pause automatic memory reviews" in machine.run(dry_run=True)["actions"]
    assert not machine.state.exists()
    assert "automatic memory reviews: paused" in machine.run()["actions"]
    assert not memory_review.auto_review_enabled(machine.state)
    assert machine.hooks() == HOOKS and "memory" in machine.servers()
    remember(machine)
    assert machine.run()["actions"] == [] and not memory_review.auto_review_enabled(machine.state)

    monkeypatch.setenv(STATE_ENV, str(machine.root / "another-state"))
    machine.configure()
    assert "restored" in machine.run()["actions"][0]
    assert memory_review.auto_review_enabled(machine.root / "another-state")
    monkeypatch.setenv(STATE_ENV, str(machine.state))
    assert "automatic memory reviews: enabled" in machine.run()["actions"]
    assert memory_review.auto_review_enabled(machine.state)


def test_setup_restores_on_a_new_machine(machine, monkeypatch):
    machine.run(), remember(machine)
    assert machine.run()["status"] == "ok" and (machine.cloud / DB_NAME).is_file()
    monkeypatch.setenv(STATE_ENV, str(machine.root / "state2"))
    assert "restored" in machine.run()["actions"][0]
    with MemoryStore(machine.root / "state2") as store:
        assert store.summary()["kinds"]["rule"] == 1 and store.meta("folder") == str(machine.cloud)


def test_removing_the_setting_keeps_everything_stored(machine):
    machine.run(), remember(machine), machine.run()
    machine.configure("{}\n")
    assert machine.run(dry_run=True)["actions"] == ["would remove the memory hooks", "would remove the memory MCP server"] and machine.hooks() == HOOKS
    assert machine.run()["status"] == "changed" and machine.hooks() == set() and "memory" not in machine.servers()
    assert "mcp__memory" not in machine.settings.read_text() and (machine.cloud / DB_NAME).is_file()
    assert machine.run()["status"] == "skipped"
    machine.configure()
    machine.run()
    with MemoryStore(machine.state) as store:
        assert store.summary()["kinds"]["rule"] == 1
    assert machine.run(remove=True)["status"] == "changed" and machine.hooks() == set()


def test_setup_stops_at_a_copy_it_cannot_use(machine):
    machine.cloud.mkdir()
    (machine.cloud / DB_NAME).write_bytes(b"not a database" * 400)
    result = machine.run()
    assert result["status"] == "failed" and str(machine.cloud) in result["message"] and ".." not in result["message"]
    assert not (machine.state / DB_NAME).exists() and not machine.settings.exists() and machine.servers() == {}


def test_somebody_elses_server_of_that_name_is_left_alone(machine):
    other = {"type": "stdio", "command": "npx", "args": ["other-memory"], "env": {}}
    machine.registry.write_text(json.dumps({"mcpServers": {"memory": other}}))
    result = machine.run()
    assert result["status"] == "failed" and "already called memory" in result["message"] and machine.servers() == {"memory": other}
    machine.configure("{}\n")
    machine.run()
    assert machine.servers() == {"memory": other}


def test_memory_is_part_of_the_defaults_only_when_configured(tmp_path):
    plain, configured = claude_profile.SetupContext(bin_dir=tmp_path), claude_profile.SetupContext(bin_dir=tmp_path, memory_dir=tmp_path / "m")
    assert "memory" not in claude_profile.owner_names(plain) and "memory" in claude_profile.owner_names(configured)
    declaration = claude_profile.memory_declaration(configured)
    for group in declaration.hooks.values():
        assert group["matcher"] == ""  # a null here makes Claude Code reject the whole settings file
    assert f"{memory_review.MESSAGES} 条用户消息" in declaration.labels["Stop"]
    assert f"{memory_review.STEPS} 个模型步骤" in declaration.labels["Stop"]


def test_removing_all_settings_covers_memory_even_when_unconfigured(monkeypatch, tmp_path):
    settings = tmp_path / "settings.json"
    hook = {"matcher": "", "hooks": [{"type": "command", "command": f"{tmp_path}/mpclaude-memory hook"}]}
    settings.write_text(json.dumps({"hooks": {"Stop": [hook], "PreCompact": [hook]}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("MPCLAUDE_SETTINGS", raising=False)
    assert claude_setup.main(["remove", "--settings", str(settings), "--bin-dir", str(tmp_path)]) == 0
    assert "mpclaude-memory" not in settings.read_text()
