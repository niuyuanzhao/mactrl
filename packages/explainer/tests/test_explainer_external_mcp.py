from __future__ import annotations

import json
from pathlib import Path
import stat

import pytest
from pydantic import ValidationError

from mpcore.credentials import CredentialBroker, SecretRef
from mpexplainer.composition import build_external_mcp_servers, build_runtime
from mpexplainer.runtime import ExplainRuntimeConfig, build_explain_cli_argv, evaluate_pre_tool_hook
from mpexplainer.settings import ExplainerSettings, ExternalMcpServer
from mpexplainer.tools_mcp import ExplainToolsConfig


@pytest.mark.parametrize(("data", "message"), [
    ({}, "non-empty command"),
    ({"command": "  "}, "non-empty command"),
    ({"type": "http"}, "valid http:// or https:// URL"),
    ({"type": "sse", "url": "ftp://fixture.invalid/mcp"}, "valid http:// or https:// URL"),
    ({"type": "http", "url": "https://"}, "valid http:// or https:// URL"),
    ({"type": "http", "url": "https://fixture.invalid/mcp", "env": {"MODE": "read"}}, "only supported for stdio"),
    ({"command": "tool", "allowed_tools": []}, "at least 1 item"),
    ({"command": "tool", "allowed_tools": ["read*"]}, "MCP tool identifiers"),
    ({"command": "tool", "allowed_tools": ["read,Write"]}, "MCP tool identifiers"),
    ({"command": "tool", "allowed_tools": [""]}, "MCP tool identifiers"),
    ({"command": "tool", "env": {"bad-name": "read"}}, "Invalid environment variable name"),
    ({"command": "tool", "secret_env": {"bad-name": {"name": "private", "source": "env", "location": "SOURCE"}}},
     "Invalid environment variable name"),
    ({"command": "tool", "extra_option": True}, "Extra inputs are not permitted"),
])
def test_external_mcp_transport_and_tool_validation(data, message):
    with pytest.raises(ValidationError, match=message):
        ExternalMcpServer.model_validate(data)


def test_external_mcp_rejects_literal_secret_without_echoing_it():
    with pytest.raises(ValidationError, match="declare it under secret_env") as error:
        ExplainerSettings(external_mcp_servers={"fixture": {"command": "tool", "env": {"API_TOKEN": "test-only-value"}}})
    assert "test-only-value" not in str(error.value)


@pytest.mark.parametrize("name", ["ExplainTools", "eXPLAINtOOLS", "", "bad.name", "bad name", "a" * 65])
def test_external_mcp_rejects_reserved_and_invalid_server_names(name):
    with pytest.raises(ValidationError, match="external MCP server name"):
        ExplainerSettings(external_mcp_servers={name: {"command": "tool"}})


def test_external_mcp_server_names_are_unique_case_insensitively():
    with pytest.raises(ValidationError, match="duplicate external MCP server name"):
        ExplainerSettings(external_mcp_servers={"Fixture": {"command": "tool"}, "fixture": {"command": "tool"}})


@pytest.fixture
def settings() -> ExplainerSettings:
    return ExplainerSettings(external_mcp_servers={
        "Fixture-Read": ExternalMcpServer(
            command="fixture-reader",
            args=["--stdio"],
            env={"MODE": "read"},
            secret_env={
                "FIXTURE_TOKEN": SecretRef(name="private", source="env", location="SOURCE"),
                "UNSET_TOKEN": SecretRef(name="absent", source="env", location="UNSET"),
            },
            allowed_tools=["read.z", "Lookup_Item", "read.z"],
        ),
        "Remote": ExternalMcpServer(type="http", url="https://fixture.invalid/mcp"),
        "Stream": ExternalMcpServer(type="sse", url="http://fixture.invalid/sse"),
        "Local": ExternalMcpServer(command="fixture-local"),
        "Disabled": ExternalMcpServer(command="fixture-off", enabled=False),
    })


def test_build_external_mcp_servers_projects_only_enabled_entries(settings):
    without_broker, allowlist = build_external_mcp_servers(settings)
    assert without_broker == {
        "Fixture-Read": {"type": "stdio", "command": "fixture-reader", "args": ["--stdio"], "env": {"MODE": "read"}},
        "Remote": {"type": "http", "url": "https://fixture.invalid/mcp"},
        "Stream": {"type": "sse", "url": "http://fixture.invalid/sse"},
        "Local": {"type": "stdio", "command": "fixture-local", "args": []},
    }
    assert allowlist == {"Fixture-Read": ("Lookup_Item", "read.z"), "Remote": ("*",), "Stream": ("*",), "Local": ("*",)}


def test_build_runtime_writes_private_config_with_both_kinds_of_mcp_server(tmp_path, settings):
    cache = tmp_path / "nested-cache"
    broker = CredentialBroker(env={"SOURCE": "test-only-value"})
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=cache)
    runtime = build_runtime(
        settings, cfg, tools_config=ExplainToolsConfig(workspace_root=tmp_path, cache_dir=cache),
        on_event=None, broker=broker,
    )
    config_file = runtime._prepare_runtime_files()
    assert isinstance(config_file, Path) and config_file.name == "mcp-config.json"
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_file.parent.stat().st_mode) == 0o700
    servers = json.loads(config_file.read_text())["mcpServers"]
    explain_tools = servers.pop("ExplainTools")
    assert explain_tools["args"][:2] == ["-m", "mpexplainer.tools_mcp"]
    assert "test-only-value" not in Path(explain_tools["args"][-1]).read_text()
    expected_servers, expected_allowlist = build_external_mcp_servers(settings)
    expected_servers["Fixture-Read"]["env"]["FIXTURE_TOKEN"] = "test-only-value"
    assert servers == expected_servers
    assert runtime.config.external_mcp_allowlist == expected_allowlist
    assert cfg.external_mcp_allowlist == {}
    assert "test-only-value" not in settings.model_dump_json()

    # Filesystem mode does not prevent the same-UID CLI from reading the nested config.
    for tool, payload in (("Read", {"file_path": str(config_file)}),
                          ("Grep", {"path": str(config_file.parent)}),
                          ("Glob", {"path": str(config_file.parent), "pattern": "*.json"})):
        assert evaluate_pre_tool_hook(tool, payload, config=runtime.config)["permissionDecision"] == "deny"
    public_file = cache / "public.txt"
    public_file.write_text("public")
    assert evaluate_pre_tool_hook("Read", {"file_path": str(public_file)}, config=runtime.config)["permissionDecision"] == "allow"


@pytest.mark.parametrize("override", [{}, {"Fixture-Read": ("Lookup_Item",)}])
def test_build_runtime_preserves_explicit_policy_and_supports_external_only(tmp_path, settings, override):
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path, external_mcp_allowlist=override)
    runtime = build_runtime(settings.model_copy(update={"tools_mcp": False}), cfg, tools_config=None, on_event=None)
    config_file = runtime._prepare_runtime_files()
    assert config_file is not None
    assert set(json.loads(config_file.read_text())["mcpServers"]) == {"Fixture-Read", "Remote", "Stream", "Local"}
    assert runtime.config.external_mcp_allowlist == override


def test_explain_cli_argv_preserves_legacy_and_appends_exact_external_patterns(tmp_path):
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path)
    kwargs = {"eid": "main", "session_id": "test", "settings_file": tmp_path / "settings.json",
              "system_prompt_file": tmp_path / "prompt.md"}
    mcp_config_file = tmp_path / "mcp-config.json"
    legacy = build_explain_cli_argv(cfg, **kwargs, mcp_config_file=mcp_config_file)
    allowed_index = legacy.index("--allowedTools") + 1
    builtins = "Read,Grep,Glob,Agent,WebSearch,WebFetch,ListAgents,SendMessage"
    assert legacy[allowed_index] == builtins + ",mcp__ExplainTools__*"

    external = cfg.model_copy(update={
        "external_mcp_allowlist": {"Remote": ("*", "lookup"), "Fixture-Read": ("Lookup_Item", "read.z")},
    })
    argv = build_explain_cli_argv(external, **kwargs, mcp_config_file=mcp_config_file)
    assert argv == [*legacy[:allowed_index], legacy[allowed_index] +
                    ",mcp__Fixture-Read__Lookup_Item,mcp__Fixture-Read__read.z,mcp__Remote__*", *legacy[allowed_index + 1:]]
    no_mcp = build_explain_cli_argv(external, **kwargs)
    assert no_mcp[no_mcp.index("--allowedTools") + 1] == builtins
    assert "--strict-mcp-config" not in no_mcp


def test_external_mcp_hook_fails_closed_and_preserves_legacy_gates(tmp_path):
    cfg = ExplainRuntimeConfig(workspace_root=tmp_path, cache_dir=tmp_path, external_mcp_allowlist={
        "Fixture-Read": ("Lookup_Item",), "Remote": ("*",), "eXplainTools": ("*",),
    })
    for name in ("mCp__fixture-read__LOOKUP_item", "mcp__REMOTE__another.tool"):
        decision = evaluate_pre_tool_hook(name, {}, config=cfg)
        assert decision == {"permissionDecision": "allow", "permissionDecisionReason": f"allowlisted external MCP tool: {name}"}
    for name in ("mcp__Fixture-Read__mutate", "mcp__Unknown__Lookup_Item", "mcp__Remote__", "mcp__Remote__bad tool",
                 "mcp__Remote__another__tool", "mcp__Remote", "mcp__ExplainTools__unknown"):
        decision = evaluate_pre_tool_hook(name, {}, config=cfg)
        assert decision == {"permissionDecision": "deny", "permissionDecisionReason": f"unknown or disallowed tool: {name}"}
    for name in ("Write", "bash", "NotebookEdit"):
        assert evaluate_pre_tool_hook(name, {}, config=cfg)["permissionDecision"] == "deny"
    off = cfg.model_copy(update={"lean_auto": "off"})
    # External MCP Lean tools respect lean_auto while non-Lean external tools stay allowed.
    for name in ("mcp__Remote__lean_verify", "mcp__Remote__lean_goal"):
        assert evaluate_pre_tool_hook(name, {}, config=cfg)["permissionDecision"] == "allow"
        assert evaluate_pre_tool_hook(name, {}, config=off)["permissionDecision"] == "deny"
    assert evaluate_pre_tool_hook("mcp__Remote__compute_eval", {}, config=off)["permissionDecision"] == "allow"
    for name in ("mcp__ExplainTools__lean_verify", "mcp__ExplainTools__lean_goal"):
        assert evaluate_pre_tool_hook(name, {}, config=cfg)["permissionDecision"] == "deny"


def test_explainer_bundle_borrows_shared_compute_service_and_auto_attaches_http_mcp(tmp_path):
    from mpcompute.service import ComputeService
    from mpexplainer.bundle import ExplainerBundle
    from mpworkspace.config import WorkspaceConfig

    docs = tmp_path / "docs"
    docs.mkdir()
    ws_cfg = WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache")
    compute_svc = ComputeService(root=tmp_path / "compute-state")
    bundle = ExplainerBundle.from_workspace_config(
        ws_cfg,
        compute_service=compute_svc,
        compute_mcp_url="http://127.0.0.1:8850/mcp/compute",
    )
    try:
        assert bundle._snippet is compute_svc.lean
        assert bundle._owns_snippet is False
        assert bundle.runtime is not None
        assert bundle.runtime.config.external_mcp_allowlist["compute"] == ("*",)
        mcp_file = bundle.runtime._prepare_runtime_files()
        assert mcp_file is not None
        servers = json.loads(mcp_file.read_text(encoding="utf-8"))["mcpServers"]
        assert servers["compute"] == {"type": "http", "url": "http://127.0.0.1:8850/mcp/compute"}
    finally:
        bundle.close()
        compute_svc.close()

    # User-declared compute entry (including enabled=False) is never overridden by auto-wiring.
    ws_cfg_disabled = WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state2",
        cache_dir=tmp_path / "cache2",
        bundle_settings={
            "explainer": {
                "external_mcp_servers": {
                    "compute": {"type": "http", "url": "http://127.0.0.1:9999/mcp", "enabled": False},
                },
            },
        },
    )
    bundle2 = ExplainerBundle.from_workspace_config(
        ws_cfg_disabled,
        compute_mcp_url="http://127.0.0.1:8850/mcp/compute",
    )
    try:
        assert bundle2.runtime is not None
        assert "compute" not in bundle2.runtime.config.external_mcp_allowlist
    finally:
        bundle2.close()


def test_explainer_bundle_lazy_dedicated_compute_runtime_isolates_prompt_and_files(tmp_path):
    from mpcompute.service import ComputeService
    from mpexplainer.bundle import ExplainerBundle
    from mpworkspace.config import WorkspaceConfig

    docs = tmp_path / "docs"
    docs.mkdir()
    ws_cfg = WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache")
    compute_svc = ComputeService(root=tmp_path / "compute-state")
    bundle = ExplainerBundle.from_workspace_config(
        ws_cfg,
        compute_service=compute_svc,
        compute_mcp_url="http://127.0.0.1:8850/mcp/compute",
    )
    try:
        # Compute runtime is lazy until requested with create=True.
        assert bundle.runtime is not None
        assert bundle.compute_runtime is None
        assert bundle._runtime_for("compute", create=False) is None

        # Update main config before creating compute runtime; lazy creation inherits latest settings.
        bundle._ui_config["model_alias"] = "sonnet"
        bundle._ui_config["main_effort"] = "medium"
        bundle.runtime.update_config({"model_alias": "sonnet", "effort": "medium"})

        comp_rt = bundle._runtime_for("compute", create=True)
        assert comp_rt is not None and comp_rt is not bundle.runtime
        assert bundle.compute_runtime is comp_rt
        assert comp_rt.config.model_alias == "sonnet"
        assert comp_rt.config.effort == "medium"
        assert comp_rt.status_snapshot()["eid"] == "compute"
        assert bundle.runtime.status_snapshot()["eid"] == "main"

        main_mcp = bundle.runtime._prepare_runtime_files()
        comp_mcp = comp_rt._prepare_runtime_files()
        assert main_mcp is not None and comp_mcp is not None
        assert main_mcp.parent != comp_mcp.parent
        assert comp_mcp.parent.name == "compute"
        comp_prompt = comp_rt._sys_prompt_file.read_text(encoding="utf-8")
        main_prompt = bundle.runtime._sys_prompt_file.read_text(encoding="utf-8")
        assert "compute-graph" in comp_prompt
        assert '"params"' in comp_prompt
        assert "compute-graph" not in main_prompt
        for prompt in (main_prompt, comp_prompt):
            assert all(term in prompt for term in (
                "`compute_julia`", "JuMP", "termination status", "`compute_octave`",
                "`compute_eval`", "`compute_sage`", "Lean 4", "formal proof",
            ))
        assert "LOCALLY_SOLVED" in comp_prompt and "FriCAS" in comp_prompt
        assert json.loads(comp_mcp.read_text(encoding="utf-8"))["mcpServers"]["compute"]["url"] == "http://127.0.0.1:8850/mcp/compute"

        # Session keys for main and compute do not evict each other.
        bundle._set_session_key("main", ("main", "rev1"))
        bundle._set_session_key("compute", ("compute", "rev2"))
        assert bundle._get_session_key("main") == ("main", "rev1")
        assert bundle._get_session_key("compute") == ("compute", "rev2")
        bundle._set_session_key("compute", None)
        assert bundle._get_session_key("main") == ("main", "rev1")
    finally:
        bundle.close()
        compute_svc.close()

