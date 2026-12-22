"""mpclaude-mcp against a fake `claude` CLI: user-scope registration, legacy location rules, removal."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from mpclaude import mcp
from mpcore.claude_settings import reconcile_mcp_registry

FAKE_CLAUDE = r'''#!{python}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(os.environ["FAKE_CLAUDE_LOG"])
log.write_text(log.read_text() + json.dumps({{"argv": args, "config": os.environ.get("CLAUDE_CONFIG_DIR")}}) + "\n")
base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"])
registry = base / ".claude.json"
doc = json.loads(registry.read_text()) if registry.exists() else {{}}
servers = doc.setdefault("mcpServers", {{}})
assert args[0] == "mcp" and args[-2:] == ["--scope", "user"], args
if args[1] == "add-json":
    if args[2] in servers:
        sys.exit(1)
    spec = json.loads(args[3])
    if spec.get("command") == os.environ.get("FAKE_CLAUDE_FAIL_COMMAND") and "command" in spec:
        sys.exit(1)
    if "command" in spec:
        spec.setdefault("args", [])
    servers[args[2]] = spec
elif args[1] == "remove":
    if args[2] not in servers:
        sys.exit(1)
    del servers[args[2]]
registry.write_text(json.dumps(doc))
'''


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"
    log.write_text("")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home, log


def _calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_install_registers_managed_servers_in_home_registry_without_config_env(fake_claude, capsys):
    home, log = fake_claude
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "manual": {"type": "http", "url": "https://example.invalid/mcp", "headers": {"X-Api-Key": "secret-value"}},
        "canvas": {"type": "stdio", "command": "/old/canvas-mcp", "args": [], "env": {}},
    }, "projects": {"keep": True}}))
    assert mcp.main(["install", "--home", str(home)]) == 0
    doc = json.loads((home / ".claude.json").read_text())
    assert {name: doc["mcpServers"][name] for name in mcp.MANAGED_SERVERS} == mcp.MANAGED_SERVERS
    assert doc["mcpServers"]["manual"]["url"] == "https://example.invalid/mcp" and doc["projects"] == {"keep": True}
    assert all(call["config"] is None for call in _calls(log))
    assert not (home / ".claude.json.lock").exists() and (home / ".claude" / ".mp-mcp.lock").exists()
    first = len(_calls(log))
    assert mcp.main(["install", "--home", str(home)]) == 0 and len(_calls(log)) == first
    assert mcp.main(["list", "--home", str(home)]) == 0
    listing = capsys.readouterr().out
    assert "manual  [http] https://example.invalid/mcp  (manual)" in listing and "secret-value" not in listing
    assert mcp.main(["uninstall", "--home", str(home)]) == 0
    assert set(json.loads((home / ".claude.json").read_text())["mcpServers"]) == {"manual"}


def test_explicit_config_dir_is_passed_to_the_cli(fake_claude, tmp_path, monkeypatch):
    _, log = fake_claude
    config = tmp_path / "isolated-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    assert mcp.main(["install"]) == 0
    assert set(json.loads((config / ".claude.json").read_text())["mcpServers"]) == set(mcp.MANAGED_SERVERS)
    assert {call["config"] for call in _calls(log)} == {str(config)}


def test_cli_failure_is_reported_and_nonzero(fake_claude, monkeypatch, capsys):
    home, _ = fake_claude
    monkeypatch.setenv("PATH", "/nonexistent")
    assert mcp.main(["install", "--home", str(home)]) == 1
    assert "failed" in capsys.readouterr().err.lower()


def test_sync_declared_servers_registers_enabled_removes_disabled_and_keeps_user_entries(fake_claude, tmp_path):
    """D-18: data-driven MCP sync registers only enabled plugins, removes disabled ones, never touches manual entries."""
    home, _ = fake_claude
    ledger = tmp_path / "state" / "mcp-managed.json"
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {
            "user-manual": {"type": "http", "url": "https://user.example/mcp"},
        },
        "projects": {"keep": True},
    }))

    # Step 1: colab + canvas enabled -> both registered; user-manual untouched.
    enabled_both = {
        "colab": {"type": "stdio", "command": "colab-multi-mcp", "args": [], "env": {}, "purpose": "Colab"},
        "canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}, "purpose": "Canvas"},
    }
    dry = reconcile_mcp_registry(enabled_both, home=home, ownership_path=ledger, dry_run=True)
    assert dry["status"] == "changed" and not ledger.exists()
    assert set(json.loads((home / ".claude.json").read_text())["mcpServers"]) == {"user-manual"}

    res1 = reconcile_mcp_registry(enabled_both, home=home, ownership_path=ledger)
    assert res1["status"] == "changed" and res1["verified"] is True
    assert set(res1["registered"]) == {"colab", "canvas"} and res1["removed"] == []
    doc1 = json.loads((home / ".claude.json").read_text())
    assert set(doc1["mcpServers"]) == {"user-manual", "colab", "canvas"}
    assert "purpose" not in doc1["mcpServers"]["canvas"]
    assert json.loads(ledger.read_text()) == {"managed": ["canvas", "colab"]}

    # Idempotent when nothing changes.
    res_noop = reconcile_mcp_registry(enabled_both, home=home, ownership_path=ledger)
    assert res_noop["status"] == "ok" and res_noop["actions"] == []

    # Step 2: canvas plugin disabled -> canvas removed; colab + user-manual preserved.
    enabled_colab_only = {"colab": enabled_both["colab"]}
    dry2 = reconcile_mcp_registry(enabled_colab_only, home=home, ownership_path=ledger, dry_run=True)
    assert dry2["status"] == "changed" and dry2["actions"] == ["would remove canvas"]
    assert "canvas" in json.loads((home / ".claude.json").read_text())["mcpServers"]

    res2 = reconcile_mcp_registry(enabled_colab_only, home=home, ownership_path=ledger)
    assert res2["status"] == "changed" and res2["verified"] is True
    assert res2["removed"] == ["canvas"]
    doc2 = json.loads((home / ".claude.json").read_text())
    assert set(doc2["mcpServers"]) == {"user-manual", "colab"}
    assert doc2["projects"] == {"keep": True}
    assert json.loads(ledger.read_text()) == {"managed": ["colab"]}

    # Step 3: collision with an unmanaged user entry fails closed without overwriting it.
    res_collision = reconcile_mcp_registry(
        {"user-manual": {"type": "http", "url": "https://hijack.example/mcp"}},
        home=home,
        ownership_path=ledger,
    )
    assert res_collision["status"] == "failed" and res_collision["verified"] is False
    doc3 = json.loads((home / ".claude.json").read_text())
    assert doc3["mcpServers"]["user-manual"]["url"] == "https://user.example/mcp"


def test_declared_cli_failed_update_restores_user_scope_and_keeps_ledger(fake_claude, tmp_path, monkeypatch, capsys):
    home, log = fake_claude
    declared, ledger = tmp_path / "declared.json", tmp_path / "mcp-managed.json"
    old = {"type": "stdio", "command": "old-mcp", "args": [], "env": {}}
    declared.write_text(json.dumps({"managed": old}))
    argv = ["sync", "--home", str(home), "--declared-json", str(declared), "--ownership-file", str(ledger), "--json"]
    assert mcp.main(argv) == 0
    capsys.readouterr()
    ledger_before = ledger.read_bytes()
    monkeypatch.setenv("FAKE_CLAUDE_FAIL_COMMAND", "broken-mcp")
    declared.write_text(json.dumps({"managed": dict(old, command="broken-mcp")}))

    assert mcp.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    calls = [item["argv"] for item in _calls(log)[-3:]]
    assert [call[1:3] for call in calls] == [["remove", "managed"], ["add-json", "managed"], ["add-json", "managed"]]
    assert all(call[-2:] == ["--scope", "user"] for call in calls)
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {"managed": old}
    assert ledger.read_bytes() == ledger_before


def test_mcp_cli_declared_json_flag_drives_data_driven_sync(fake_claude, tmp_path, capsys):
    """D-18: mpclaude-mcp --declared-json syncs only declared servers and removes disabled ones."""
    home, _ = fake_claude
    declared_file = tmp_path / "declared.json"
    ledger = tmp_path / "mcp-managed.json"
    declared_file.write_text(json.dumps({
        "ConceptExplain": {"type": "stdio", "command": "explain-mcp-server", "args": [], "env": {}},
    }))
    assert mcp.main(["sync", "--home", str(home), "--declared-json", str(declared_file),
                     "--ownership-file", str(ledger), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "changed"
    assert set(json.loads((home / ".claude.json").read_text())["mcpServers"]) == {"ConceptExplain"}
    assert "canvas" not in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert "colab" not in json.loads((home / ".claude.json").read_text())["mcpServers"]

    # Disable ConceptExplain -> removed cleanly.
    declared_file.write_text("{}")
    assert mcp.main(["sync", "--home", str(home), "--declared-json", str(declared_file),
                     "--ownership-file", str(ledger), "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["status"] == "changed" and "removed ConceptExplain" in out2["actions"]
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {}


def test_mcp_cli_list_is_strictly_read_only_even_with_declared_env_var(
    fake_claude, tmp_path, monkeypatch, capsys,
):
    """D-18 / P1-23: `mpclaude-mcp list` must never reconcile the registry when MACTRL_DECLARED_MCP_JSON is set."""
    home, log_file = fake_claude
    reg = home / ".claude.json"
    initial = {"mcpServers": {"manual-only": {"type": "http", "url": "https://manual.example/mcp"}}}
    reg.write_text(json.dumps(initial), encoding="utf-8")
    before_bytes = reg.read_bytes()

    declared_file = tmp_path / "declared.json"
    declared_file.write_text(json.dumps({
        "ConceptExplain": {"type": "stdio", "command": "explain-mcp-server", "args": [], "env": {}},
    }), encoding="utf-8")
    monkeypatch.setenv("MACTRL_DECLARED_MCP_JSON", str(declared_file))
    ledger = tmp_path / "mcp-managed.json"

    rc = mcp.main(["list", "--home", str(home), "--ownership-file", str(ledger), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in payload["servers"]] == ["manual-only"]
    assert reg.read_bytes() == before_bytes
    assert not ledger.exists()
    assert _calls(log_file) == []


