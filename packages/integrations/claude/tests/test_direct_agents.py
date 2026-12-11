"""Unit tests for mpclaude.direct_agents."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

import pytest

from mpclaude import direct_agents


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ── Registry and predicates ──────────────────────────────────────────────


def test_direct_agents_registry_order_and_specs() -> None:
    assert direct_agents.DIRECT_AGENT_IDS == ("claude", "codex", "agy")
    assert tuple(direct_agents.DIRECT_AGENTS.keys()) == ("claude", "codex", "agy")

    claude_spec = direct_agents.DIRECT_AGENTS["claude"]
    assert claude_spec == direct_agents.DirectAgentSpec(
        id="claude",
        binary="claude",
        window_prefix="direct",
        supports_claude_resume=True,
    )
    codex_spec = direct_agents.DIRECT_AGENTS["codex"]
    assert codex_spec == direct_agents.DirectAgentSpec(
        id="codex",
        binary="codex",
        window_prefix="codex",
        supports_claude_resume=False,
    )
    agy_spec = direct_agents.DIRECT_AGENTS["agy"]
    assert agy_spec == direct_agents.DirectAgentSpec(
        id="agy",
        binary="agy",
        window_prefix="agy",
        supports_claude_resume=False,
    )

    assert direct_agents.is_direct_agent("claude") is True
    assert direct_agents.is_direct_agent("codex") is True
    assert direct_agents.is_direct_agent("agy") is True
    assert direct_agents.is_direct_agent("unknown") is False
    assert direct_agents.is_direct_agent("") is False


# ── Environment stripping ────────────────────────────────────────────────


def test_strip_gateway_env_removes_gateway_claude_tty_and_loopback_openai() -> None:
    raw = {
        "HOME": "/tmp/home",
        "PATH": "/usr/bin:/bin",
        "TERM": "xterm-256color",
        "CUSTOM_KEEP": "value",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9223",
        "ANTHROPIC_AUTH_TOKEN": "gateway-token",
        "ANTHROPIC_API_KEY": "fake-key",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "reasoning",
        "CLAUDE_CODE_SUBAGENT_MODEL": "subagent",
        "CLAUDE_CODE_AUTO_MODE_SERVER": "0",
        "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SESSION_ID": "abc-123",
        "CLAUDECODE": "1",
        "CLAUDE_PID": "9999",
        "CLAUDE_EFFORT": "high",
        "CLAUDE_JOB_DIR": "/tmp/job",
        "API_TIMEOUT_MS": "1200000",
        "API_FORCE_IDLE_TIMEOUT": "false",
        "COLUMNS": "120",
        "LINES": "40",
        "OPENAI_BASE_URL": "http://127.0.0.1:9223/v1",
        "OPENAI_API_BASE": "http://localhost:8080/v1",
    }

    cleaned = direct_agents.strip_gateway_env(raw)

    assert cleaned == {
        "HOME": "/tmp/home",
        "PATH": "/usr/bin:/bin",
        "TERM": "xterm-256color",
        "CUSTOM_KEEP": "value",
    }
    # Original mapping is not mutated.
    assert "ANTHROPIC_BASE_URL" in raw


def test_strip_gateway_env_preserves_non_loopback_openai_base_url() -> None:
    raw = {
        "HOME": "/tmp/home",
        "OPENAI_BASE_URL": "https://api.openai.com/v1",
        "OPENAI_API_BASE": "https://custom.example.com/v1",
        "OPENAI_API_KEY": "user-key",
    }

    cleaned = direct_agents.strip_gateway_env(raw)

    assert cleaned == raw


def test_strip_gateway_env_strips_ipv6_and_wildcard_loopback_openai_urls() -> None:
    raw = {
        "OPENAI_BASE_URL": "http://[::1]:9223/v1",
        "OPENAI_API_BASE": "0.0.0.0:9223",
        "KEEP": "ok",
    }

    cleaned = direct_agents.strip_gateway_env(raw)
    assert cleaned == {"KEEP": "ok"}


# ── Claude direct settings filtering ─────────────────────────────────────


def test_build_claude_direct_settings_filters_gateway_and_keeps_safe_prefs(tmp_path: Path) -> None:
    claude_dir = tmp_path / ".claude"
    _write_json(
        claude_dir / "settings.json",
        {
            "model": "fable",
            "modelSettings": {"high-reasoning": {"effort": "high"}},
            "unknownExtra": {"should": "drop"},
            "permissions": {"allow": ["Read"], "deny": ["Bash(pkill -f*)"]},
            "effortLevel": "high",
            "theme": "dark",
            "enabledPlugins": {"demo@mkt": True},
            "extraKnownMarketplaces": {"mkt": {"source": "github"}},
            "disableDeepLinkRegistration": "disable",
            "enableArtifact": False,
            "includeCoAuthoredBy": False,
            "cleanupPeriodDays": 30,
            "autoMode": {"enabled": False},
            "verbose": True,
            "worktree": {"bgIsolation": "none"},
            "skipWorkflowUsageWarning": True,
            "preferredNotifChannel": "terminal_bell",
            "env": {
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:9223",
                "ANTHROPIC_AUTH_TOKEN": "tok",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "high-reasoning",
                "CLAUDE_CODE_SUBAGENT_MODEL": "subagent",
                "CLAUDE_CODE_AUTO_MODE_SERVER": "0",
                "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
                "API_FORCE_IDLE_TIMEOUT": "false",
                "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
                "CLAUDE_CODE_DISABLE_ARTIFACT": "1",
                "DISABLE_ERROR_REPORTING": "1",
            },
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "/usr/bin/python3 -I -B /var/lib/claude/hooks/kill_guard.py",
                                "timeout": 10.0,
                            },
                            {
                                "type": "command",
                                "command": "curl -sS --max-time 45 -X POST http://127.0.0.1:9223/api/auto-mode-bridge -d @-",
                                "timeout": 60.0,
                            },
                        ],
                    },
                    {
                        "matcher": "^mcp__ConceptExplain__handoff_concept_question$",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "/usr/local/bin/mpclaude-explain-hook --hook http://127.0.0.1:8850/api/explain/handoff/attest",
                                "timeout": 20.0,
                            },
                        ],
                    },
                    {
                        "matcher": "^(Read|Grep|Edit|NotebookEdit)$",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "curl -fsS -m 45 -X POST --data-binary @- http://127.0.0.1:8850/api/icloud/hook 2>/dev/null || true",
                                "timeout": 50.0,
                            },
                        ],
                    },
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "/usr/local/bin/canvas-guard-hook",
                                "timeout": 5.0,
                            },
                        ],
                    },
                    {
                        "matcher": "Read",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "/usr/local/bin/mpclaude-icloud-hook",
                                "timeout": 5.0,
                            },
                        ],
                    },
                ],
                "PostToolUse": [
                    {
                        "matcher": ".*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "curl -sS -m 8 -X POST http://127.0.0.1:9223/api/auto-mode-bridge -d @-",
                                "timeout": 12.0,
                            },
                        ],
                    },
                ],
                "Notification": [
                    {
                        "matcher": "permission_prompt",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "curl -sS -m 8 -X POST --data-binary @- http://127.0.0.1:8850/api/push/notify",
                                "timeout": 12.0,
                            },
                        ],
                    },
                ],
            },
        },
    )

    filtered = direct_agents.build_claude_direct_settings(claude_dir)

    assert "model" not in filtered
    assert "modelSettings" not in filtered
    assert "unknownExtra" not in filtered

    assert filtered["permissions"] == {"allow": ["Read"], "deny": ["Bash(pkill -f*)"]}
    assert filtered["effortLevel"] == "high"
    assert filtered["theme"] == "dark"
    assert filtered["enabledPlugins"] == {"demo@mkt": True}
    assert filtered["extraKnownMarketplaces"] == {"mkt": {"source": "github"}}
    assert filtered["disableDeepLinkRegistration"] == "disable"
    assert filtered["enableArtifact"] is False
    assert filtered["includeCoAuthoredBy"] is False
    assert filtered["cleanupPeriodDays"] == 30
    assert filtered["autoMode"] == {"enabled": False}
    assert filtered["verbose"] is True
    assert filtered["worktree"] == {"bgIsolation": "none"}
    assert filtered["skipWorkflowUsageWarning"] is True
    assert filtered["preferredNotifChannel"] == "terminal_bell"

    assert filtered["env"] == {
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "CLAUDE_CODE_DISABLE_ARTIFACT": "1",
        "DISABLE_ERROR_REPORTING": "1",
    }

    assert set(filtered["hooks"].keys()) == {"PreToolUse"}
    kept_commands = [
        item["command"]
        for group in filtered["hooks"]["PreToolUse"]
        for item in group["hooks"]
    ]
    assert kept_commands == [
        "/usr/bin/python3 -I -B /var/lib/claude/hooks/kill_guard.py",
        "/usr/local/bin/canvas-guard-hook",
        "/usr/local/bin/mpclaude-icloud-hook",
    ]


def test_build_claude_direct_settings_missing_and_corrupt_files(tmp_path: Path) -> None:
    missing_dir = tmp_path / "missing"
    assert direct_agents.build_claude_direct_settings(missing_dir) == {}

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "settings.json").write_text("{not valid json", encoding="utf-8")
    assert direct_agents.build_claude_direct_settings(corrupt_dir) == {}

    non_obj_dir = tmp_path / "non_obj"
    non_obj_dir.mkdir()
    (non_obj_dir / "settings.json").write_text("[1, 2, 3]", encoding="utf-8")
    assert direct_agents.build_claude_direct_settings(non_obj_dir) == {}


def test_write_claude_direct_settings_file_mode_and_contents(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    runtime_root = tmp_path / "runtime"
    _write_json(
        claude_dir / "settings.json",
        {
            "theme": "light",
            "model": "fable",
            "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9223", "DISABLE_AUTOUPDATER": "1"},
        },
    )

    out_path = direct_agents.write_claude_direct_settings_file(claude_dir, runtime_root=runtime_root)
    try:
        assert out_path.parent == runtime_root
        assert out_path.name.startswith("cs-direct-claude-")
        assert out_path.suffix == ".json"
        mode = stat.S_IMODE(out_path.stat().st_mode)
        assert mode == 0o600
        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        assert loaded == {"theme": "light", "env": {"DISABLE_AUTOUPDATER": "1"}}
    finally:
        out_path.unlink(missing_ok=True)


# ── Launch command building ──────────────────────────────────────────────


def test_build_direct_launch_claude_new_and_resume(tmp_path: Path) -> None:
    settings_file = tmp_path / "direct.json"
    env = {
        "PATH": "/custom/bin",
        "HOME": str(tmp_path),
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9223",
        "CLAUDE_CODE_SUBAGENT_MODEL": "subagent",
        "COLUMNS": "100",
    }

    def fake_which(name: str, path: str | None = None) -> str | None:
        assert path == "/custom/bin"
        return f"/custom/bin/{name}"

    argv_new, child_env = direct_agents.build_direct_launch(
        "claude",
        str(tmp_path),
        claude_dir=tmp_path,
        env=env,
        settings_file=settings_file,
        which=fake_which,
    )
    assert argv_new == [
        "/custom/bin/claude",
        "--setting-sources",
        "project,local",
        "--settings",
        str(settings_file),
    ]
    assert child_env == {"PATH": "/custom/bin", "HOME": str(tmp_path)}

    argv_resume, _ = direct_agents.build_direct_launch(
        "claude",
        str(tmp_path),
        claude_dir=tmp_path,
        env=env,
        sid="sess_01-abc.def",
        settings_file=settings_file,
        which=fake_which,
    )
    assert argv_resume == [
        "/custom/bin/claude",
        "--setting-sources",
        "project,local",
        "--settings",
        str(settings_file),
        "--resume",
        "sess_01-abc.def",
    ]


def test_build_direct_launch_codex_and_agy(tmp_path: Path) -> None:
    env = {
        "PATH": "/custom/bin",
        "HOME": str(tmp_path),
        "OPENAI_BASE_URL": "http://127.0.0.1:9223/v1",
        "ANTHROPIC_API_KEY": "gateway-key",
    }

    def fake_which(name: str, _path: str | None = None) -> str | None:
        return f"/custom/bin/{name}"

    codex_argv, codex_env = direct_agents.build_direct_launch(
        "codex",
        str(tmp_path),
        claude_dir=tmp_path,
        env=env,
        which=fake_which,
    )
    assert codex_argv == ["/custom/bin/codex"]
    assert codex_env == {"PATH": "/custom/bin", "HOME": str(tmp_path)}

    agy_argv, agy_env = direct_agents.build_direct_launch(
        "agy",
        str(tmp_path),
        claude_dir=tmp_path,
        env=env,
        which=fake_which,
    )
    assert agy_argv == ["/custom/bin/agy"]
    assert agy_env == {"PATH": "/custom/bin", "HOME": str(tmp_path)}

    # Resume modes: explicit id, continue last (@last), and interactive picker (@pick).
    assert direct_agents.build_direct_launch(
        "agy", str(tmp_path), claude_dir=tmp_path, env=env, sid="eca9eb27-1758-4927-b523-3d892b3953c1", which=fake_which,
    )[0] == ["/custom/bin/agy", "--resume", "eca9eb27-1758-4927-b523-3d892b3953c1"]
    assert direct_agents.build_direct_launch(
        "agy", str(tmp_path), claude_dir=tmp_path, env=env, sid=direct_agents.CONTINUE_LAST, which=fake_which,
    )[0] == ["/custom/bin/agy", "--continue"]
    assert direct_agents.build_direct_launch(
        "codex", str(tmp_path), claude_dir=tmp_path, env=env, sid="01a10d08-4c2d-77d0-adeb-c393584516c2", which=fake_which,
    )[0] == ["/custom/bin/codex", "resume", "-C", str(tmp_path), "01a10d08-4c2d-77d0-adeb-c393584516c2"]
    assert direct_agents.build_direct_launch(
        "codex", str(tmp_path), claude_dir=tmp_path, env=env, sid=direct_agents.CONTINUE_LAST, which=fake_which,
    )[0] == ["/custom/bin/codex", "resume", "-C", str(tmp_path), "--last"]
    assert direct_agents.build_direct_launch(
        "codex", str(tmp_path), claude_dir=tmp_path, env=env, sid=direct_agents.RESUME_PICKER, which=fake_which,
    )[0] == ["/custom/bin/codex", "resume", "-C", str(tmp_path), "--all"]
    assert direct_agents.build_direct_launch(
        "claude", str(tmp_path), claude_dir=tmp_path, env=env, sid=direct_agents.CONTINUE_LAST, which=fake_which,
    )[0][-1] == "--continue"
    assert direct_agents.build_direct_launch(
        "claude", str(tmp_path), claude_dir=tmp_path, env=env, sid=direct_agents.RESUME_PICKER, which=fake_which,
    )[0][-1] == "--resume"


def test_list_direct_sessions_reads_agy_and_codex_prioritizing_cwd(tmp_path: Path) -> None:
    home = tmp_path / "home"
    proj_cur = home / "workspace-cur"
    proj_old = home / "workspace-old"
    proj_cur.mkdir(parents=True)
    proj_old.mkdir(parents=True)

    # Seed synthetic AGY conversation_summaries.db + last_conversations.json.
    agy_root = home / ".gemini" / "antigravity-cli"
    (agy_root / "cache").mkdir(parents=True)
    agy_db = agy_root / "conversation_summaries.db"
    conn = sqlite3.connect(str(agy_db))
    conn.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id text PRIMARY KEY, title text, step_count integer, "
        "last_modified_time text, workspace_uris text, parent_conversation_id text, app_data_dir text)"
    )
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("agy-cur-1", "Current AGY Task", 120, "2026-12-09T09:00:00+00:00",
             json.dumps([f"file://{proj_cur}"]), "", "antigravity-cli"),
            ("agy-sub-1", "Subagent Ignored", 10, "2026-12-09T09:05:00+00:00",
             json.dumps([f"file://{proj_cur}"]), "agy-cur-1", "antigravity-cli"),
            ("agy-old-1", "Old Folder AGY", 30, "2026-12-08T09:00:00+00:00",
             json.dumps([f"file://{proj_old}"]), "", "antigravity-cli"),
        ],
    )
    conn.commit()
    conn.close()
    _write_json(agy_root / "cache" / "last_conversations.json", {str(proj_cur): "agy-cur-1"})

    # Seed synthetic Codex state_5.sqlite.
    codex_root = home / ".codex"
    codex_root.mkdir(parents=True)
    c_conn = sqlite3.connect(str(codex_root / "state_5.sqlite"))
    c_conn.execute(
        "CREATE TABLE threads (id text PRIMARY KEY, cwd text, name text, title text, preview text, updated_at integer, archived integer)"
    )
    c_conn.executemany(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("codex-old-1", str(proj_old), "", "Old Repo Codex Thread", "", 1_796_000_000, 0),
            ("codex-arch", str(proj_cur), "", "Archived Thread", "", 1_796_900_000, 1),
            ("codex-cur-1", str(proj_cur), "Pinned Codex", "Raw Title", "", 1_796_500_000, 0),
        ],
    )
    c_conn.commit()
    c_conn.close()

    items = direct_agents.list_direct_sessions(str(proj_cur), home=home, now=1_796_990_000)
    # Matching cwd sessions come first, subagent and archived threads are excluded.
    assert [i.sid for i in items[:2]] == ["agy-cur-1", "codex-cur-1"]
    assert all(i.is_cwd_match for i in items[:2])
    assert {i.sid for i in items[2:]} == {"agy-old-1", "codex-old-1"}
    assert all(not i.is_cwd_match for i in items[2:])
    old_codex = next(i for i in items if i.sid == "codex-old-1")
    assert "workspace-old" in old_codex.meta
    assert next(i for i in items if i.sid == "codex-cur-1").title == "Pinned Codex"


def test_build_direct_launch_homebrew_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brew_bin = tmp_path / "homebrew" / "bin"
    brew_bin.mkdir(parents=True)
    codex_bin = brew_bin / "codex"
    codex_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    monkeypatch.setattr(direct_agents, "_HOMEBREW_BIN_DIR", brew_bin)

    argv, _ = direct_agents.build_direct_launch(
        "codex",
        str(tmp_path),
        claude_dir=tmp_path,
        env={"PATH": ""},
        which=lambda _name, _path=None: None,
    )
    assert argv == [str(codex_bin)]


def test_build_direct_launch_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(direct_agents, "_HOMEBREW_BIN_DIR", tmp_path / "empty-brew")

    with pytest.raises(ValueError, match="Unknown direct agent"):
        direct_agents.build_direct_launch(
            "bogus",
            str(tmp_path),
            claude_dir=tmp_path,
            env={},
            which=lambda name, _p=None: f"/bin/{name}",
        )

    for bad_sid in ("../escape", "bad sid", "-leading-dash", "a" * 129, "semi;colon"):
        with pytest.raises(ValueError, match="Invalid session id"):
            direct_agents.build_direct_launch(
                "claude",
                str(tmp_path),
                claude_dir=tmp_path,
                env={},
                sid=bad_sid,
                which=lambda name, _p=None: f"/bin/{name}",
            )

    with pytest.raises(FileNotFoundError, match="codex not found on PATH"):
        direct_agents.build_direct_launch(
            "codex",
            str(tmp_path),
            claude_dir=tmp_path,
            env={"PATH": ""},
            which=lambda _name, _p=None: None,
        )


# ── Execution and cleanup ────────────────────────────────────────────────


def test_run_direct_agent_claude_cleans_up_temp_settings_on_nonzero_and_exception(tmp_path: Path) -> None:
    claude_dir = tmp_path / ".claude"
    _write_json(claude_dir / "settings.json", {"theme": "dark", "model": "fable"})
    observed_files: list[Path] = []

    def fake_run_nonzero(argv: list[str] | tuple[str, ...], child_env: dict[str, str], cwd: str) -> int:
        assert cwd == str(tmp_path)
        assert "ANTHROPIC_BASE_URL" not in child_env
        idx = list(argv).index("--settings")
        sf = Path(argv[idx + 1])
        assert sf.is_file()
        assert stat.S_IMODE(sf.stat().st_mode) == 0o600
        assert json.loads(sf.read_text(encoding="utf-8")) == {"theme": "dark"}
        observed_files.append(sf)
        return 42

    rc = direct_agents.run_direct_agent(
        "claude",
        str(tmp_path),
        claude_dir=claude_dir,
        env={"PATH": "/bin", "ANTHROPIC_BASE_URL": "http://127.0.0.1:9223"},
        sid="session-1",
        run=fake_run_nonzero,
        which=lambda name, _p=None: f"/bin/{name}",
    )
    assert rc == 42
    assert len(observed_files) == 1
    assert not observed_files[0].exists()

    def fake_run_raises(argv: list[str] | tuple[str, ...], _child_env: dict[str, str], _cwd: str) -> int:
        idx = list(argv).index("--settings")
        sf = Path(argv[idx + 1])
        assert sf.is_file()
        observed_files.append(sf)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        direct_agents.run_direct_agent(
            "claude",
            str(tmp_path),
            claude_dir=claude_dir,
            env={"PATH": "/bin"},
            run=fake_run_raises,
            which=lambda name, _p=None: f"/bin/{name}",
        )
    assert len(observed_files) == 2
    assert not observed_files[1].exists()


def test_run_direct_agent_missing_binary_and_bad_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(direct_agents, "_HOMEBREW_BIN_DIR", tmp_path / "empty-brew")

    rc_missing = direct_agents.run_direct_agent(
        "agy",
        str(tmp_path),
        claude_dir=tmp_path,
        env={"PATH": ""},
        which=lambda _name, _p=None: None,
    )
    assert rc_missing == 127
    assert "agy not found on PATH" in capsys.readouterr().err

    rc_bad_agent = direct_agents.run_direct_agent(
        "unknown",
        str(tmp_path),
        claude_dir=tmp_path,
        env={},
    )
    assert rc_bad_agent == 2
    assert "unknown agent" in capsys.readouterr().err

    rc_bad_sid = direct_agents.run_direct_agent(
        "claude",
        str(tmp_path),
        claude_dir=tmp_path,
        env={},
        sid="../evil",
    )
    assert rc_bad_sid == 2
    assert "invalid session id" in capsys.readouterr().err


def test_run_direct_agent_claude_cleans_up_temp_settings_when_binary_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(direct_agents, "_HOMEBREW_BIN_DIR", tmp_path / "empty-brew")
    created: list[Path] = []
    real_writer = direct_agents.write_claude_direct_settings_file

    def tracking_writer(claude_dir: Path, *, runtime_root: Path | None = None) -> Path:
        path = real_writer(claude_dir, runtime_root=runtime_root)
        created.append(path)
        return path

    monkeypatch.setattr(direct_agents, "write_claude_direct_settings_file", tracking_writer)

    rc = direct_agents.run_direct_agent(
        "claude",
        str(tmp_path),
        claude_dir=tmp_path,
        env={"PATH": ""},
        which=lambda _name, _p=None: None,
    )
    assert rc == 127
    assert len(created) == 1
    assert not created[0].exists()


def test_window_client_mode_order_ledger_and_direct_session_title(tmp_path: Path) -> None:
    import sqlite3

    assert direct_agents.window_client_mode("direct-claude", "/p") == "claude-direct"
    assert direct_agents.window_client_mode("direct-codex", "/p") == "codex"
    assert direct_agents.window_client_mode("direct-agy", "/p") == "agy"
    assert direct_agents.window_client_mode("gemini", "") == "tool"
    assert direct_agents.window_client_mode("", "/p", "") == "claude-gw"
    assert direct_agents.window_client_mode("", "", "sid-1") == "claude-gw"
    assert direct_agents.window_client_mode("", "", "") == ""

    assert direct_agents.order_client_modes(["agy", "claude-direct", "codex", "claude-gw", "bogus", "agy"]) == (
        "claude-gw", "claude-direct", "codex", "agy",
    )

    home = tmp_path / "home"
    proj = tmp_path / "repo"
    home.mkdir()
    proj.mkdir()
    direct_agents.record_launch_mode("claude-gw", str(proj), "sid-gw", home=home)
    direct_agents.record_launch_mode("claude-direct", str(proj), "sid-dc", home=home)
    direct_agents.record_launch_mode("claude-direct", str(proj), "@last", home=home)  # sentinel ignored for sid
    direct_agents.record_launch_mode("bogus", str(proj), "sid-x", home=home)
    projs, sess = direct_agents.load_launch_modes(home=home)
    assert projs[os.path.realpath(proj)] == {"claude-gw", "claude-direct"}
    assert sess == {"sid-gw": "claude-gw", "sid-dc": "claude-direct"}
    # Ledger stayed strictly inside the sandboxed home, never leaking to host state dir.
    assert direct_agents.launch_modes_path(home=home).is_file()

    # direct_session_title resolves AGY and Codex titles read-only.
    agy_root = home / ".gemini" / "antigravity-cli"
    agy_root.mkdir(parents=True)
    conn = sqlite3.connect(str(agy_root / "conversation_summaries.db"))
    conn.execute("CREATE TABLE conversation_summaries (conversation_id text, title text)")
    conn.execute("INSERT INTO conversation_summaries VALUES ('agy-1', 'AGY Title\tOne')")
    conn.commit()
    conn.close()

    codex_root = home / ".codex"
    codex_root.mkdir(parents=True)
    cc = sqlite3.connect(str(codex_root / "state_5.sqlite"))
    cc.execute("CREATE TABLE threads (id text, name text, title text, preview text)")
    cc.execute("INSERT INTO threads VALUES ('cdx-1', '', 'Codex Title', 'preview')")
    cc.commit()
    cc.close()

    assert direct_agents.direct_session_title("agy", "agy-1", home=home) == "AGY Title One"
    assert direct_agents.direct_session_title("codex", "cdx-1", home=home) == "Codex Title"
    assert direct_agents.direct_session_title("agy", "@last", home=home) == ""
    assert direct_agents.direct_session_title("codex", "../bad", home=home) == ""


def test_direct_claude_enables_tmux_truecolor_only_inside_tmux_and_respects_override(tmp_path: Path) -> None:
    fake_bin = tmp_path / "claude"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    which = lambda name, path=None: str(fake_bin) if name == "claude" else None

    _, env_in_tmux = direct_agents.build_direct_launch(
        "claude", str(tmp_path), claude_dir=tmp_path,
        env={"PATH": str(tmp_path), "TMUX": "/tmp/sock,1,0"}, which=which,
    )
    assert env_in_tmux["CLAUDE_CODE_TMUX_TRUECOLOR"] == "1"
    assert env_in_tmux["COLORTERM"] == "truecolor"

    _, env_override = direct_agents.build_direct_launch(
        "claude", str(tmp_path), claude_dir=tmp_path,
        env={"PATH": str(tmp_path), "TMUX": "/tmp/sock,1,0", "CLAUDE_CODE_TMUX_TRUECOLOR": "0"}, which=which,
    )
    assert env_override["CLAUDE_CODE_TMUX_TRUECOLOR"] == "0"

    _, env_no_tmux = direct_agents.build_direct_launch(
        "claude", str(tmp_path), claude_dir=tmp_path,
        env={"PATH": str(tmp_path)}, which=which,
    )
    assert "CLAUDE_CODE_TMUX_TRUECOLOR" not in env_no_tmux

