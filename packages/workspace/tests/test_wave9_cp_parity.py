"""Legacy parity tests for control-panel items C2, C3, C5 and W5 (routes editor, restart, policies, MCP, jobs)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import sys
import textwrap
from typing import Any

import pytest

from mpcore.cache import WorkPool
from mpcore.process import ProcessResult
from mpworkspace.background import BackgroundLoops, core_background_jobs
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel import ControlPanelBundle, ControlPanelOverrides, build_control_panel_service
from mpworkspace.control_panel.colab import CcuStore, ColabService, ColabSettings
from mpworkspace.control_panel.gateway import release_status_line
from mpworkspace.control_panel.gcp_credits import GcpCreditReconciler, RelayUnavailable, load_relay_ops
from mpworkspace.control_panel.policy_io import RoutesFile, replace_route_candidates
from mpworkspace.control_panel.settings import ControlPanelSettings
from mpworkspace.control_panel.validators import gateway_policy_validator, gateway_routes_validator


def _config(tmp_path: Path, section: dict[str, Any] | None = None) -> WorkspaceConfig:
    return WorkspaceConfig(
        docs_root=tmp_path / "docs", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
        bundle_settings={} if section is None else {"control-panel": section},
    )


def _proc(argv: Sequence[str], rc: int | None = 0, out: bytes = b"", err: bytes = b"",
          timed_out: bool = False) -> ProcessResult:
    return ProcessResult(argv=tuple(argv), returncode=rc, stdout=out, stderr=err,
                         timed_out=timed_out, duration_ms=10)


# ── C2: comment-heavy routes.yaml round-trip and restart semantics ────────

_COMMENT_HEAVY_ROUTES = textwrap.dedent("""\
    # Top-level architecture note: keep every comment intact on save.
    search:
      # Search routing rationale line 1.
      # Search routing rationale line 2.
      route: fast
    cache:
      enabled: true
      key_prefix: gw_cc
    vision:
      preprocess_provider: gemini
      preprocess_model: antigravity/gemini-lite(low)
      preprocess_max_tokens: 8192
      preprocess_prompt: 'Keep terminal output, errors, paths, filenames, UI labels, selected
        items, and highlighted regions verbatim.'
      cache:
        enabled: true
        dir: /data/cache/vision_text
        prompt_version: v1
    # Premium pool notes: never edit this list when saving a single route.
    premium_routes:
    - reasoning          # primary pool comment
    routes:
      # Lead-in comment for reasoning (must stay above the first item).
      # Second lead-in line.
      reasoning:
      - upstream: claude-api/model-a
        provider: anthropic
        image: true
        efforts: {low: low, medium: medium, high: high, xhigh: xhigh, max: max}
      # Inter-candidate comment: anchor between item 0 and item 1.
      - upstream: antigravity/model-b-high
        provider: gemini
        image: false
        efforts: {low: 1024, medium: 8192, high: 64000, xhigh: 64000, max: 64000}
      # Trailing comment inside reasoning (before fast).
      fast:
      # Lead-in comment for fast.
      - upstream: openai/model-c
        provider: openai
        image: false
        efforts: {low: minimal, medium: minimal, high: minimal, xhigh: minimal, max: minimal}
    # Direct table comment (zero-indent comment outside routes).
    direct:
      plain-model:
        upstream: openai/model-c
        provider: openai
    fallbacks: {}
""")


def test_comment_heavy_routes_save_preserves_every_comment_and_edits_only_the_target_route(tmp_path: Path) -> None:
    path = tmp_path / "routes.yaml"
    path.write_text(_COMMENT_HEAVY_ROUTES, encoding="utf-8")
    before_inode = os.stat(path).st_ino
    before_comments = [line for line in _COMMENT_HEAVY_ROUTES.splitlines() if line.strip().startswith("#")]

    eff_a = "{low: low, medium: medium, high: high, xhigh: xhigh, max: max}"
    eff_b = "{low: 1024, medium: 8192, high: 64000, xhigh: 64000, max: 64000}"
    # Edit only `reasoning` through RoutesFile (inode kept, gateway schema validates);
    # inter-candidate comments survive without moving to other sections.
    routes = RoutesFile(path, gateway_routes_validator)
    good, detail = routes.set_candidates("reasoning", [
        {"upstream": "antigravity/model-b-high", "provider": "gemini", "image": True, "efforts": eff_b},
    ])
    assert good, detail
    after = path.read_text(encoding="utf-8")
    assert os.stat(path).st_ino == before_inode
    after_comments = [line for line in after.splitlines() if line.strip().startswith("#")]
    assert after_comments == before_comments
    # Unedited sections stay byte-identical; every comment survives in order.
    before_head, before_rest = _COMMENT_HEAVY_ROUTES.split("  reasoning:\n", 1)
    after_head, after_rest = after.split("  reasoning:\n", 1)
    assert after_head == before_head
    assert after_rest.split("  fast:\n", 1)[1] == before_rest.split("  fast:\n", 1)[1]
    assert "Keep terminal output, errors, paths, filenames, UI labels, selected\n    items," in after
    assert "fast:\n  # Lead-in comment for fast." in after
    # No-op save of a route with lead-in comments is byte-for-byte identical, including wrapped quoted scalars.
    eff_c = "{low: minimal, medium: minimal, high: minimal, xhigh: minimal, max: minimal}"
    same = replace_route_candidates(_COMMENT_HEAVY_ROUTES, "fast", [
        {"upstream": "openai/model-c", "provider": "openai", "image": False, "efforts": eff_c},
    ])
    assert same == _COMMENT_HEAVY_ROUTES
    # Optional per-route-member input_budget survives round-trip candidate saves cleanly.
    ok_b, detail_b = routes.set_candidates("fast", [
        {"upstream": "openai/model-c", "provider": "openai", "image": False, "efforts": eff_c, "input_budget": 90000},
    ])
    assert ok_b and detail_b == ""
    assert "input_budget: 90000" in path.read_text(encoding="utf-8")
    # Missing route returns the legacy Chinese refusal (not a silent rewrite).
    bad, detail = routes.set_candidates("no-such-route", [
        {"upstream": "openai/model-c", "provider": "openai", "image": False, "efforts": eff_a},
    ])
    assert not bad and detail == "route 'no-such-route' 不在 routes.yaml 中"


def test_per_route_context_override_writes_and_clears_input_budget_in_place(tmp_path: Path) -> None:
    routes_path = tmp_path / "routes.yaml"
    routes_path.write_text(_COMMENT_HEAVY_ROUTES, encoding="utf-8")
    before_inode = os.stat(routes_path).st_ino

    svc = build_control_panel_service(_config(tmp_path, {
        "policies": {"routes_file": str(routes_path)},
    }))
    try:
        r_set = asyncio.run(svc.policies.context_override({
            "route": "fast", "upstream": "openai/model-c", "value": 90000,
        }))
        assert r_set.status == 200 and r_set.body["ok"] is True and r_set.body["value"] == 90000
        assert os.stat(routes_path).st_ino == before_inode
        assert "input_budget: 90000" in routes_path.read_text(encoding="utf-8")

        r_clr = asyncio.run(svc.policies.context_override({
            "route": "fast", "upstream": "openai/model-c", "value": "clear",
        }))
        assert r_clr.status == 200 and r_clr.body["ok"] is True and r_clr.body["value"] is None
        assert os.stat(routes_path).st_ino == before_inode
        assert "input_budget:" not in routes_path.read_text(encoding="utf-8")
    finally:
        svc.close()



def test_ucp_restart_unconfigured_503_default_macctl_argv_and_deployment_result_line(tmp_path: Path) -> None:
    # Default target comes from gateway.macctl; profile flag included when configured.
    settings = ControlPanelSettings.model_validate({
        "gateway": {"macctl": "/opt/homebrew/bin/macctl", "macctl_profile": str(tmp_path / "profile.yaml")},
    })
    assert settings.restart_targets()["ucp"].argv == [
        "/opt/homebrew/bin/macctl", "run", "--profile", str(tmp_path / "profile.yaml"), "docker", "up", "gateway",
    ]
    assert settings.restart_targets()["ucp"].timeout_s == 900.0

    # Release status extraction prefers stdout's final deployment_result over noisy stderr.
    stdout = (
        b'{"event": "release_phase", "phase": "draining"}\n'
        b'[changed] replace:gateway: {"event": "deployment_result", "phase": "completed"}\n'
    )
    stderr = b"docker compose warning: very long stderr tail\n" * 20
    line, obj = release_status_line(stdout, stderr)
    assert line == '{"event": "deployment_result", "phase": "completed"}'
    assert obj == {"event": "deployment_result", "phase": "completed"}

    seen: list[tuple[list[str], float]] = []
    outcomes = [
        _proc([], 0, stdout, stderr),
        _proc([], 1, b"", b'mactrl run docker up: Deploy hook failed: {"event": "deployment_blocked", "code": "busy"}\n'),
        _proc([], None, b"", b"", timed_out=True),
    ]

    def runner(argv: Sequence[str], timeout: float) -> ProcessResult:
        seen.append((list(argv), timeout))
        return outcomes.pop(0)

    # Unconfigured target returns 503 (never 400); unknown service stays 400.
    unconfigured = build_control_panel_service(_config(tmp_path))
    configured = build_control_panel_service(
        _config(tmp_path, {"gateway": {"macctl": "/opt/homebrew/bin/macctl"}}),
        overrides=ControlPanelOverrides(ucp={"restart_runner": runner}),
    )

    async def run() -> None:
        assert (await unconfigured.ucp.restart({"svc": "ucp"})).status == 503
        assert (await unconfigured.ucp.restart({"svc": "unknown"})).status == 400

        ok_reply = await configured.ucp.restart({"svc": "ucp"})
        assert ok_reply.status == 200
        assert ok_reply.body["detail"] == '{"event": "deployment_result", "phase": "completed"}'
        assert ok_reply.body["deployment"] == {"event": "deployment_result", "phase": "completed"}
        assert seen[-1] == (["/opt/homebrew/bin/macctl", "run", "docker", "up", "gateway"], 900.0)

        blocked = await configured.ucp.restart({"svc": "ucp"})
        assert blocked.status == 502 and blocked.body["error"] == "restart_failed"
        assert blocked.body["detail"] == '{"event": "deployment_blocked", "code": "busy"}'

        timed = await configured.ucp.restart({"svc": "ucp"})
        assert timed.status == 504 and timed.body == {"error": "timeout"}

        # Missing executable uses the legacy error code.
        def missing(_argv: Sequence[str], _timeout: float) -> ProcessResult:
            raise FileNotFoundError("macctl")

        broken = build_control_panel_service(
            _config(tmp_path, {"gateway": {"macctl": "/opt/homebrew/bin/macctl"}}),
            overrides=ControlPanelOverrides(ucp={"restart_runner": missing}),
        )
        try:
            miss = await broken.ucp.restart({"svc": "ucp"})
            assert miss.status == 503 and miss.body == {"error": "docker_not_found"}
        finally:
            broken.close()

    try:
        asyncio.run(run())
    finally:
        unconfigured.close()
        configured.close()


# ── C3: policy validators return the legacy normalized dictionary ─────────

def test_policy_validators_return_legacy_normalized_dicts_without_comment() -> None:
    compaction = gateway_policy_validator("compaction_policy")(json.dumps({
        "_comment": "note", "proactive": {"enabled": True, "trigger_tokens": 700000},
    }).encode())
    assert isinstance(compaction, dict) and "_comment" not in compaction
    assert compaction["proactive"]["trigger_tokens"] == 700000

    decision = gateway_policy_validator("decision_policy")(json.dumps({
        "_comment": "note", "enabled": True,
    }).encode())
    assert isinstance(decision, dict) and "_comment" not in decision and decision["enabled"] is True

    subagent = gateway_policy_validator("subagent_policy")(json.dumps({
        "_comment": "note", "enabled": True, "mode": "follow_main",
    }).encode())
    assert isinstance(subagent, dict) and "_comment" not in subagent and subagent["mode"] == "follow_main"


# ── C5: Claude declarations default and fail-closed MCP removal ───────────

def test_claude_settings_defaults_load_managed_declarations_and_mcp_descriptions(tmp_path: Path) -> None:
    settings = ControlPanelSettings()
    assert settings.claude.hook_declarations == "mpclaude.claude_profile:managed_declarations"
    assert settings.claude.mcp_declarations == "mpclaude.mcp:managed_descriptions"
    service = build_control_panel_service(_config(tmp_path))
    try:
        assert service.claude.declarations()
        wants = service.claude.mcp_wants()
        assert {"colab", "canvas", "ConceptKnowledge", "ConceptExplain"} <= set(wants)
    finally:
        service.close()


def test_mcp_removal_refuses_when_declarations_absent_and_removes_via_reconciler(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    claude_json = home / ".claude.json"
    claude_json.write_text(json.dumps({
        "mcpServers": {
            "colab": {"type": "stdio", "command": "colab-multi-mcp", "args": [], "env": {}},
            "manual": {"type": "http", "url": "https://manual.invalid/mcp"},
        }
    }))
    calls: list[list[str]] = []

    def cli(argv: Sequence[str], _env: Mapping[str, str], _timeout: float) -> ProcessResult:
        calls.append(list(argv))
        if argv[:3] == ["claude", "mcp", "remove"]:
            doc = json.loads(claude_json.read_text())
            doc["mcpServers"].pop(argv[3], None)
            claude_json.write_text(json.dumps(doc))
            return _proc(argv, 0)
        return _proc(argv, 1)

    # With declarations unavailable, refusing removal MUST happen before any CLI call.
    no_decl = build_control_panel_service(
        _config(tmp_path, {"claude": {"mcp_declarations": None}}),
        overrides=ControlPanelOverrides(claude={"env": {"HOME": str(home)}, "runner": cli}),
    )
    # With the default declaration, colab is refused (repo_managed, legacy Chinese detail)
    # and a manual entry is removed through McpRegistryReconciler.remove().
    default_decl = build_control_panel_service(
        _config(tmp_path),
        overrides=ControlPanelOverrides(claude={"env": {"HOME": str(home)}, "runner": cli}),
    )

    async def run() -> None:
        refused = await no_decl.claude.mcp_post({"remove": {"name": "colab"}})
        assert refused.status == 400 and refused.body["error"] == "declarations_unavailable"
        assert calls == []

        managed = await default_decl.claude.mcp_post({"remove": {"name": "colab"}})
        assert managed.status == 400 and managed.body["error"] == "repo_managed"
        assert "由仓库管理" in managed.body["detail"]
        assert calls == []

        removed = await default_decl.claude.mcp_post({"remove": {"name": "manual"}})
        assert removed.status == 200
        assert calls == [["claude", "mcp", "remove", "manual", "--scope", "user"]]
        # The reconciler creates its per-config lock file beside settings.
        assert (home / ".claude" / ".mp-mcp.lock").exists()

    try:
        asyncio.run(run())
    finally:
        no_decl.close()
        default_decl.close()


# ── W5: --no-background honours CCU sampler; GCP credit reconciler job ────

class _FakeSlotRegistry:
    def list_slots(self) -> tuple[tuple[int, ...], int | None]:
        return (1,), 1

    def resolve(self, slot: int | None = None) -> tuple[int, str]:
        return (slot or 1), "slot-1"


class _SpyDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[int | None, str, Any]] = []

    def dispatch_with_slot(self, slot: int | None, operation_id: str, payload: Any) -> tuple[int, Any]:
        self.calls.append((slot, operation_id, payload))
        if payload["args"] == ["usage"]:
            return 1, {"returncode": 0, "stdout": "Current balance: 10.0\nUsage rate: 0.5/hr\nActive assignments: 1\n",
                       "stderr": ""}
        return 1, {"returncode": 0, "stdout": "No active sessions\n", "stderr": ""}


def test_ccu_sampler_is_only_a_background_job_so_no_background_makes_zero_cli_calls(tmp_path: Path) -> None:
    spy = _SpyDispatcher()
    colab = ColabService(ColabSettings(ccu_sample_interval_s=0.05), registry=_FakeSlotRegistry(), dispatcher=spy,
                         ccu=CcuStore(tmp_path / "ccu.sqlite3"))
    config = _config(tmp_path)
    service = build_control_panel_service(config, overrides=ControlPanelOverrides(colab=colab))
    bundle = ControlPanelBundle(service)

    async def run() -> None:
        from mpworkspace.app import close_workspace_app, create_workspace_app

        # Mounting the routes without starting BackgroundLoops (what `--no-background` does)
        # must never start a sampler task or touch the Colab CLI.
        app = create_workspace_app(config, bundles=(bundle,))
        await asyncio.sleep(0.05)
        assert spy.calls == []

        # When background loops ARE started, the bundle contributes `colab-ccu-sampler`.
        jobs = {job.name: job for job in core_background_jobs(config=config, bundles=(bundle,))}
        assert "colab-ccu-sampler" in jobs
        loops = BackgroundLoops(app.settings["workspace_pool"])
        loops.add(jobs["colab-ccu-sampler"])
        assert await loops.run_once(jobs["colab-ccu-sampler"]) is True
        assert spy.calls and loops.status()["colab-ccu-sampler"]["runs"] == 1
        close_workspace_app(app)

    try:
        asyncio.run(run())
    finally:
        bundle.close()


def test_gcp_credit_reconciler_loads_explicit_path_without_sys_path_and_surfaces_status(tmp_path: Path) -> None:
    relay_root = tmp_path / "relay"
    pkg = relay_root / "ts_gcp_relay"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("MARKER = 'loaded'\n", encoding="utf-8")
    (pkg / "helper.py").write_text("def tag(slot): return f'ok:{slot}'\n", encoding="utf-8")
    (pkg / "ops.py").write_text(textwrap.dedent("""\
        from .helper import tag
        CALLS = []
        def op_reconcile(*, slot='all', headless=True, log=print):
            CALLS.append((slot, headless))
            log(f'reconciled {slot}')
            return {'slot': slot, 'tag': tag(slot)}
    """), encoding="utf-8")

    before_path = list(sys.path)
    logged: list[str] = []
    try:
        ops = load_relay_ops(relay_root)
        assert list(sys.path) == before_path
        assert str(relay_root) not in sys.path

        reconciler = GcpCreditReconciler(relay_root, log=logged.append)
        result = reconciler.run_once()
        assert result == {"slot": "all", "tag": "ok:all"}
        assert ops.CALLS == [("all", True)]
        assert logged == ["reconciled all"]

        # Negative: missing directory raises RelayUnavailable; broken package leaves sys.modules clean.
        with pytest.raises(RelayUnavailable):
            GcpCreditReconciler(tmp_path / "absent").run_once()

        broken = tmp_path / "broken-relay"
        (broken / "ts_gcp_relay").mkdir(parents=True)
        (broken / "ts_gcp_relay" / "__init__.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="boom"):
            load_relay_ops(broken)
        assert "ts_gcp_relay" not in sys.modules

        # Wiring into ControlPanelBundle.background_jobs + BackgroundLoops.status().
        config = _config(tmp_path, {"gcp_credits": {"relay_root": str(relay_root)}})
        bundle = ControlPanelBundle.from_workspace_config(config)
        try:
            async def run_loop() -> None:
                jobs = {job.name: job for job in core_background_jobs(config=config, bundles=(bundle,))}
                assert "gcp-credits-reconcile" in jobs
                job = jobs["gcp-credits-reconcile"]
                assert job.interval_s == 600.0 and job.initial_delay_s == 45.0
                pool = WorkPool()
                try:
                    loops = BackgroundLoops(pool)
                    loops.add(job)
                    assert await loops.run_once(job) is True
                    status = loops.status()["gcp-credits-reconcile"]
                    assert status["runs"] == 1 and status["failures"] == 0 and status["last_error"] is None
                finally:
                    pool.shutdown()

            asyncio.run(run_loop())
        finally:
            bundle.close()

        # Disabled when relay_root is omitted or background=False.
        off_bundle = ControlPanelBundle.from_workspace_config(_config(tmp_path))
        try:
            assert off_bundle.background_jobs(_config(tmp_path)) == []
        finally:
            off_bundle.close()
    finally:
        for name in [name for name in sys.modules if name == "ts_gcp_relay" or name.startswith("ts_gcp_relay.")]:
            sys.modules.pop(name, None)
        assert list(sys.path) == before_path
