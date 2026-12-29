"""CPA maintenance: overrides, auth policy, fingerprint sync, chores, key setters, vertex routes."""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from mpgateway.cpa import (
    cpa_auth_policy as policy_mod,
    cpa_chores as chores,
    cpa_config,
    cpa_fingerprint as fp_mod,
    cpa_keys as keys_mod,
    cpa_overrides as ov,
    cpa_sync,
)

V8_CONF = """config-version: 8
access:
  api-keys:
    - "client-key-1"
upstream:
  claude:
    header-defaults:
      user-agent: "claude-cli/2.1.220 (external, cli)"
      package-version: "0.70.0"
      runtime-version: "22.0.0"
      os: "MacOS"
      arch: "arm64"
      timeout: '600'
      timezone: "UTC"
api-keys:
    codex:
        - name: "hand-written"
          prefix: "other"
          base-url: "https://example.invalid/v1"
          keys:
            - api-key: "sk-keep-me"
    claude:
        - name: "claude-1"
          keys: []
    openai-compatibility:
        - name: "oc"
          prefix: "opencode"
          base-url: "https://example.invalid/oc"
          keys:
            - api-key: "oc-secret"
"""


def _jwt(payload: dict) -> str:
    seg = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{seg}.sig"


def _auth_file(directory: Path, name: str, *, account_id: str, plan: str, token: str, exp: int,
               disabled: bool = False) -> Path:
    id_tok = _jwt({"https://api.openai.com/auth": {"chatgpt_plan_type": plan, "chatgpt_account_id": account_id}})
    acc_tok = token if "." in token else _jwt({"sub": token, "exp": exp})
    path = directory / name
    path.write_text(json.dumps({"type": "codex", "account_id": account_id, "id_token": id_tok,
                                "access_token": acc_tok, "disabled": disabled}))
    return path


def _decl(overrides_map: dict) -> dict:
    return {"_comment": "test", "overrides": overrides_map}


def _reserve(enabled: bool = True, **extra) -> dict:
    return {"channel": "codex", "upstream_model": "gpt-reserve", "accounts": {"plan_type": ["plus"]},
            "headers": {"X-Codex-Routing-Hint": "gpt-reserve"}, "enabled": enabled, **extra}


# ── E1: brew service restart on change ──────────────────────────────────

def test_restart_if_changed_tracks_formula_version(tmp_path: Path):
    prefix = tmp_path / "brew"
    record = tmp_path / "state" / "ver.json"
    restarted: list[tuple[str, str]] = []
    assert chores.restart_if_changed(prefix, record, brew="/bin/brew",
                                     restart=lambda b, s: restarted.append((b, s))) == "not_installed"
    v1 = prefix / "Cellar" / "cliproxyapi" / "8.0.1"
    v2 = prefix / "Cellar" / "cliproxyapi" / "8.0.2"
    v1.mkdir(parents=True)
    v2.mkdir(parents=True)
    (prefix / "opt").mkdir()
    link = prefix / "opt" / "cliproxyapi"
    link.symlink_to(v1)
    assert chores.restart_if_changed(prefix, record, brew="/bin/brew",
                                     restart=lambda b, s: restarted.append((b, s))) == "recorded"
    assert restarted == []
    assert chores.restart_if_changed(prefix, record, brew="/bin/brew",
                                     restart=lambda b, s: restarted.append((b, s))) == "unchanged"
    link.unlink()
    link.symlink_to(v2)
    assert chores.restart_if_changed(prefix, record, brew="/bin/brew",
                                     restart=lambda b, s: restarted.append((b, s))) == "restarted"
    assert restarted == [("/bin/brew", "cliproxyapi")] and json.loads(record.read_text()) == {"version": "8.0.2"}


# ── E2: CPA overrides + sync ────────────────────────────────────────────

@pytest.mark.parametrize(("name", "entry", "code"), [
    ("other/gpt-reserve", _reserve(), "name_prefix_must_be_codex"),
    ("codex/gpt-reserve", _reserve(base_url="https://evil.invalid"), "unknown_field:base_url"),
    ("codex/gpt-reserve", _reserve(headers={"Authorization": "Bearer x"}), "header_not_allowed"),
    ("codex/gpt-reserve", _reserve(enabled="yes"), "enabled_must_be_bool"),
    ("codex/gpt-reserve", {**_reserve(), "accounts": {"email": ["a@b"]}}, "accounts_must_select_by_plan_type"),
])
def test_override_validation_rejects_unsafe_declarations(name, entry, code):
    with pytest.raises(ov.Invalid, match=code):
        ov.validate(_decl({name: entry}))


def test_override_planning_and_v8_splice_preserve_foreign_groups_and_reclaim_compact_saves(tmp_path: Path):
    auth = tmp_path / "auth"
    auth.mkdir()
    now = 1_800_000_000
    _auth_file(auth, "01-old.json", account_id="acct-1", plan="plus", token="old-tok", exp=now + 3600)
    _auth_file(auth, "02-fresh.json", account_id="acct-1", plan="plus", token="fresh-tok", exp=now + 7200)
    _auth_file(auth, "03-exp.json", account_id="acct-2", plan="plus", token="exp-tok", exp=now + 60)
    (auth / "04-broken.json").write_text("{bad")
    accounts, unreadable = ov.read_accounts(auth)
    assert unreadable == 1
    doc = _decl({"codex/gpt-reserve": _reserve(), "codex/gpt-second": _reserve()})
    groups, items = ov.plan(doc, accounts, now=now)
    assert items["codex/gpt-reserve"]["state"] == "active" and items["codex/gpt-reserve"]["rendered"] == 1
    assert [a.get("skipped") for a in items["codex/gpt-reserve"]["accounts"]] == [
        "superseded_by_newer_login", None, "token_expired"]
    assert items["codex/gpt-second"]["accounts"][1]["skipped"] == "account_taken_by:codex/gpt-reserve"

    # Simulate a CPA-saved compact group (same-indent `- name:` under `models:`) plus a pre-v8 region.
    compact = V8_CONF.replace(
        '          keys:\n            - api-key: "sk-keep-me"\n',
        '          keys:\n            - api-key: "sk-keep-me"\n'
        '        - name: "codex-1"\n'
        '          prefix: "codex"\n'
        '          base-url: "https://chatgpt.com/backend-api/codex"\n'
        '          models:\n'
        '          - name: "gpt-reserve"\n'
        '            alias: "gpt-reserve"\n'
        '          keys:\n'
        '          - api-key: "stale-tok"\n',
    ) + "\n# >>> cpa-upstream-overrides\nold\n# <<< cpa-upstream-overrides <<<\n"
    rendered = ov.apply_v8(compact, groups, doc)
    assert "stale-tok" not in rendered and "# >>> cpa-upstream-overrides" not in rendered
    assert "sk-keep-me" in rendered and "hand-written" in rendered
    parsed = yaml.safe_load(rendered)
    codex_groups = parsed["api-keys"]["codex"]
    assert [g["name"] for g in codex_groups] == ["hand-written", f"{ov.OWNER}:codex/gpt-reserve#{ov.short_id('acct-1')}"]
    assert codex_groups[1]["headers"]["Chatgpt-Account-Id"] == "acct-1"
    status = ov.status_doc(items, declaration_sha="abc", accounts=accounts, unreadable=unreadable,
                           cpa_lists={"codex/gpt-reserve": True, "codex/gpt-second": False}, error=None)
    dumped = json.dumps(status)
    assert "fresh-tok" not in dumped and "acct-1" not in dumped


def test_cpa_sync_writes_in_place_0600_and_runs_auth_policy(tmp_path: Path):
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF)
    ino = conf.stat().st_ino
    auth = tmp_path / "auth"
    auth.mkdir()
    _auth_file(auth, "a.json", account_id="acct-9", plan="plus", token="live-tok", exp=int(time.time()) + 7200)
    agy = auth / "agy.json"
    agy.write_text(json.dumps({"type": "antigravity", "email": "hidden@example.invalid"}))
    decl = tmp_path / "decl.json"
    decl.write_text(json.dumps(_decl({"codex/gpt-reserve": _reserve()})))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"providers": {"antigravity": {"request_retry": 0, "disable_cooling": False,
                                                                    "prefix": "antigravity"}}}))
    mgmt = tmp_path / "mgmt.env"
    mgmt.write_text("CPA_MANAGEMENT_KEY=secret-mgmt-key\n")
    mgmt.chmod(0o600)
    status = tmp_path / "status.json"

    patched: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == policy_mod.PATCH_PATH:
            assert request.headers["authorization"] == "Bearer secret-mgmt-key"
            body = json.loads(request.content)
            patched.append(body)
            data = json.loads((auth / body["name"]).read_text())
            data.update({k: v for k, v in body.items() if k != "name"})
            (auth / body["name"]).write_text(json.dumps(data))
            return httpx.Response(200, json={"ok": True})
        assert request.url.path == "/v1/models" and request.headers["authorization"] == "Bearer client-key-1"
        return httpx.Response(200, json={"data": [{"id": "codex/gpt-reserve"}]})

    transport = httpx.MockTransport(handler)
    args = cpa_sync.build_parser().parse_args([
        "--conf", str(conf), "--auth-dir", str(auth), "--declaration", str(decl), "--status-file", str(status),
        "--policy", str(policy), "--management-env", str(mgmt), "--settle", "0",
    ])
    logs: list[str] = []
    assert cpa_sync.run(args, out=lambda s, e: logs.append(s), transport=transport) == 0
    assert conf.stat().st_ino == ino and oct(conf.stat().st_mode & 0o777) == "0o600"
    assert patched == [{"name": "agy.json", "request_retry": 0, "disable_cooling": False, "prefix": "antigravity"}]
    saved = json.loads(status.read_text())
    assert saved["overrides"]["codex/gpt-reserve"]["cpa_lists"] is True
    assert saved["auth_policy"] == {"error": None, "pending": {"antigravity": 0}}
    assert "secret-mgmt-key" not in status.read_text() and "hidden@example.invalid" not in status.read_text()
    # Second run in agent mode is silent and writes nothing.
    args.agent = True
    logs.clear()
    mtime = status.stat().st_mtime_ns
    assert cpa_sync.run(args, out=lambda s, e: logs.append(s), transport=transport) == 0
    assert logs == [] and status.stat().st_mtime_ns == mtime


# ── E3: CPA auth policy negative controls ───────────────────────────────

def test_auth_policy_rejects_bad_fields_and_verifies_disk_readback(tmp_path: Path):
    for bad in ({"providers": {"antigravity": {"proxy_url": "http://x"}}},
                {"providers": {"antigravity": {"request_retry": True}}},
                {"providers": {"antigravity": {"prefix": "a/b"}}},
                {"providers": {"antigravity": {"request_retry": 99}}}):
        with pytest.raises(policy_mod.Invalid):
            policy_mod.validate(bad)
    auth = tmp_path / "auth"
    auth.mkdir()
    (auth / "a.json").write_text(json.dumps({"type": "antigravity"}))
    # 200 without updating the file on disk must be counted as failed.
    no_write = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
    summary = policy_mod.apply({"providers": {"antigravity": {"request_retry": 0}}}, auth_dir=auth,
                               base="http://127.0.0.1:1", key_provider=lambda: "k", transport=no_write)
    assert summary["providers"]["antigravity"] == {"pending": 1, "patched": 0, "failed": 1}
    assert summary["error"] == "patch_failed:200"


# ── E4: Claude fingerprint sync ─────────────────────────────────────────

def test_fingerprint_measures_claude_updates_baseline_and_v8_headers_and_restarts(tmp_path: Path):
    fake_claude = tmp_path / "claude"
    fake_claude.write_text(f"""#!{sys.executable}
import json, sys, urllib.request, urllib.error
if sys.argv[1:] == ["--version"]:
    print("2.1.334 (Claude Code)")
    sys.exit(0)
settings = json.loads(open(sys.argv[sys.argv.index("--settings") + 1]).read())
req = urllib.request.Request(
    settings["env"]["ANTHROPIC_BASE_URL"] + "/v1/messages", data=b"{{}}", method="POST",
    headers={{"User-Agent": "claude-cli/2.1.334 (external, sdk-cli)", "X-Stainless-Package-Version": "0.81.0",
              "X-Stainless-Runtime-Version": "24.3.0", "X-Stainless-OS": "MacOS",
              "X-Stainless-Arch": "arm64", "X-Stainless-Timeout": "600"}})
try:
    urllib.request.urlopen(req, timeout=5)
except urllib.error.HTTPError:
    pass
""")
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF)
    baseline = tmp_path / "settings" / "claude-baseline.json"
    baseline.parent.mkdir()
    baseline.mkdir()  # Docker-created empty dir should be replaced cleanly.
    restarts: list[str] = []
    logs: list[str] = []
    assert fp_mod.run(conf, baseline, claude=str(fake_claude), brew="/bin/brew", restart=True,
                      out=lambda s, e: logs.append(s), restart_fn=lambda b, s: restarts.append(s)) == 0
    assert restarts == ["cliproxyapi"]
    assert json.loads(baseline.read_text())["user_agent"] == "claude-cli/2.1.334 (external, cli)"
    updated = yaml.safe_load(conf.read_text())["upstream"]["claude"]["header-defaults"]
    assert updated["user-agent"] == "claude-cli/2.1.334 (external, cli)" and updated["timezone"] == "UTC"
    # Second run is a no-op: no write, no restart.
    restarts.clear()
    baseline_ino = baseline.stat().st_ino
    assert fp_mod.run(conf, baseline, claude=str(fake_claude), brew="/bin/brew", restart=True,
                      out=lambda s, e: logs.append(s), restart_fn=lambda b, s: restarts.append(s)) == 0
    assert restarts == [] and baseline.stat().st_ino == baseline_ino
    # Missing v8 block refuses without restarting.
    broken = tmp_path / "broken.conf"
    broken.write_text("config-version: 8\nclaude-header-defaults:\n  user-agent: old\n")
    assert fp_mod.run(broken, None, claude=str(fake_claude), brew="/bin/brew", restart=True,
                      out=lambda s, e: logs.append(s), restart_fn=lambda b, s: restarts.append(s)) == 1
    assert restarts == [] and "claude-header-defaults" in broken.read_text()


# ── E5: chores, key setters, vertex route wiring ────────────────────────

def test_sweep_leftovers_and_opencode_session_mapping(tmp_path: Path):
    auth = tmp_path / "auth"
    logs = auth / "logs"
    old_dir = logs / "request-log-parts-request-body-1"
    new_dir = logs / "request-log-parts-request-body-2"
    odd_dir = logs / "request-log-parts-request-body-3"
    for d in (old_dir, new_dir, odd_dir):
        d.mkdir(parents=True)
    (old_dir / "body-1.tmp").write_bytes(b"x" * 100)
    (new_dir / "body-2.tmp").write_bytes(b"y" * 100)
    (odd_dir / "unexpected.txt").write_bytes(b"z")
    os.utime(old_dir / "body-1.tmp", (1000, 1000))
    os.utime(old_dir, (1000, 1000))
    os.utime(odd_dir / "unexpected.txt", (1000, 1000))
    os.utime(odd_dir, (1000, 1000))
    os.utime(new_dir / "body-2.tmp", (3000, 3000))
    os.utime(new_dir, (3000, 3000))
    assert chores.sweep_leftovers(auth, started=2000.0) == {"removed": 1, "freed": 100, "odd": 1}
    assert not old_dir.exists() and new_dir.exists() and odd_dir.exists()
    assert chores.sweep_leftovers(auth, started=None) == {"removed": 0, "freed": 0, "odd": 0}

    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF)
    assert chores.ensure_opencode_session(conf, check=True) == ("update_needed", 1)
    assert chores.ensure_opencode_session(conf) == ("updated", 1)
    assert chores.ensure_opencode_session(conf) == ("unchanged", 1)
    parsed = yaml.safe_load(conf.read_text())
    assert parsed["api-keys"]["openai-compatibility"][0]["headers"] == {"x-opencode-session": "$X-Opencode-Session"}
    assert len(list(tmp_path.glob("cliproxyapi.conf.bak-session-*"))) == 1


def test_key_setters_and_vertex_route_wiring(tmp_path: Path):
    openai_key = "sk-" + "a" * 32
    claude_key = "sk-" + "ant-" + "b" * 32
    aistudio_key = "proxy_" + "c" * 24
    vertex_key = "vk_" + "d" * 24
    ai_spec = {"base_url": "http://127.0.0.1:2048", "levels": ["max", "xhigh", "high", "medium", "low"],
               "models": ["model-one"]}
    vx_spec = {"base_url": "http://127.0.0.1:19000/anthropic", "levels": ["low", "medium", "high", "xhigh", "max"],
               "models": [{"name": "vertex/m-big", "alias": "m-big", "sources": ["aistudio/m-big"]},
                          {"name": "vertex/m-fast", "alias": "m-fast", "sources": ["antigravity/m-fast"]}],
               "routes": {"high-reasoning": "m-big", "reasoning": "m-big",
                          "general-strong": "m-fast", "general-fast": "m-fast"}}

    aistudio = keys_mod.aistudio_profile(ai_spec)
    vertex = keys_mod.vertex_profile(vx_spec)
    assert aistudio.default_settle_s == 12.0 and vertex.default_settle_s == 0.0
    text = keys_mod.apply_group(V8_CONF, keys_mod.openai_profile(), openai_key)
    text = keys_mod.apply_group(text, keys_mod.claude_profile(), claude_key)
    text = keys_mod.apply_group(text, aistudio, aistudio_key)
    text = keys_mod.apply_group(text, vertex, vertex_key)
    parsed = yaml.safe_load(text)
    assert [g["name"] for g in parsed["api-keys"]["codex"]] == ["hand-written", "openai-api"]
    assert parsed["api-keys"]["codex"][1]["keys"] == [{"api-key": openai_key, "disable-codex-cloaking": True}]
    assert [g["name"] for g in parsed["api-keys"]["claude"]] == ["claude-api", "aistudio", "vertex-api"]
    ai_group, vx_group = parsed["api-keys"]["claude"][1:]
    assert "headers" not in ai_group and vx_group["headers"] == {"x-bf-vk": vertex_key}
    assert ai_group["models"] == [{"name": "model-one", "thinking": {"levels": ai_spec["levels"]}}]
    assert vx_group["models"] == [
        {"name": model["name"], "alias": model["alias"], "thinking": {"levels": vx_spec["levels"]}}
        for model in vx_spec["models"]
    ]
    assert keys_mod.inspect_group(text, vertex) == {
        "present": True, "key_count": 1, "fingerprints": [keys_mod.key_fingerprint(vertex_key)]}
    cleared = keys_mod.apply_group(text, keys_mod.claude_profile(), None)
    assert [g["name"] for g in yaml.safe_load(cleared)["api-keys"]["claude"]] == ["aistudio", "vertex-api"]
    with pytest.raises(cpa_config.CpaConfigError):
        keys_mod.apply_group(V8_CONF, keys_mod.openai_profile(), claude_key)

    routes = tmp_path / "routes.yaml"
    routes.write_text(
        "routes:\n"
        "  high-reasoning:\n"
        "    - upstream: aistudio/m-big\n"
        "      provider: anthropic\n"
        "      image: true\n"
        "      efforts: {low: low, max: max}\n"
        "  reasoning:\n"
        "    - upstream: aistudio/m-big\n"
        "      provider: anthropic\n"
        "      image: true\n"
        "      efforts: {low: low, max: max}\n"
        "  general-strong:\n"
        "    - upstream: antigravity/m-fast\n"
        "      provider: anthropic\n"
        "      image: false\n"
        "      efforts: {low: low, max: high}\n"
        "  general-fast:\n"
        "    - upstream: antigravity/m-fast\n"
        "      provider: anthropic\n"
        "      image: false\n"
        "      efforts: {low: low, max: high}\n"
        "# keep trailing comment\n"
    )
    ino = routes.stat().st_ino
    assert keys_mod.write_vertex_routes(routes, vx_spec) is True
    assert routes.stat().st_ino == ino
    assert keys_mod.write_vertex_routes(routes, vx_spec) is False
    out = yaml.safe_load(routes.read_text())
    assert [c["upstream"] for c in out["routes"]["high-reasoning"]] == ["vertex-api/m-big", "aistudio/m-big"]
    assert out["routes"]["general-fast"][0]["image"] is False and "# keep trailing comment" in routes.read_text()


# ── Parity probe against the frozen legacy declarations (read-only) ─────

def test_parity_probe_accepts_live_cpa_declarations():
    root_env = os.environ.get("MP_PARITY_LEGACY_ROOT")
    if not root_env:
        pytest.skip("Set MP_PARITY_LEGACY_ROOT to run read-only parity probes.")
    settings_dir = Path(root_env) / "docker" / "settings"
    overrides_file = settings_dir / "cpa-upstream-overrides.json"
    if overrides_file.is_file():
        doc, digest = ov.load_declaration(overrides_file)
        assert digest and isinstance(doc["overrides"], dict)
    policy_file = settings_dir / "cpa-auth-policy.json"
    if policy_file.is_file():
        pol = policy_mod.load_policy(policy_file)
        assert "antigravity" in pol["providers"]
        assert pol["providers"]["antigravity"]["request_retry"] == 0
        assert pol["providers"]["antigravity"]["disable_cooling"] is False
    vertex_file = settings_dir / "vertex-api.json"
    if vertex_file.is_file():
        spec = keys_mod.validate_vertex_spec(json.loads(vertex_file.read_text(encoding="utf-8")))
        assert set(spec["routes"]) == keys_mod.VERTEX_ROUTES


# ── Moved from Wave 8 audit fixes & gateway CPA command/manifest coverage ──

def test_fingerprint_warns_on_coexisting_legacy_header_defaults(tmp_path: Path) -> None:
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(
        "config-version: 8\n"
        "claude-header-defaults:\n  user-agent: old\n"
        "upstream:\n  claude:\n    header-defaults:\n"
        '      user-agent: "claude-cli/2.1.334 (external, cli)"\n'
        '      package-version: "0.81.0"\n'
        '      runtime-version: "24.3.0"\n'
    )
    logs: list[tuple[str, bool]] = []
    rc = fp_mod.run(
        conf, None, claude="/fake/claude", brew="/bin/brew", restart=False,
        out=lambda text, err: logs.append((text, err)),
        runnable=lambda _: True,
        measure_fn=lambda _: {"ua": "claude-cli/2.1.334 (external, cli)", "pkg": "0.81.0", "rt": "24.3.0"},
    )
    assert rc == 0
    assert any(err and "claude-header-defaults" in text for text, err in logs)


def test_ucp_ctl_cpa_forwards_no_restart_to_fingerprint(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from mpgateway import commands as gw_commands

    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\n")
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(f"cpa_conf: {conf}\ncpa_auth_dir: {tmp_path / 'auth'}\n")
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.setattr(
        "shutil.which",
        lambda name: "/fake/claude" if name == "claude" else ("/bin/brew" if name == "brew" else None),
    )
    monkeypatch.setattr(gw_commands, "_find_session_supervisor", lambda: None)

    seen_restart: list[bool] = []
    monkeypatch.setattr(fp_mod, "run", lambda *a, restart=True, **k: seen_restart.append(restart) or 0)
    profile = SimpleNamespace(services=[], machine=None)
    assert gw_commands.macctl_command(profile, "cpa", ["--no-restart"]) == 0
    assert seen_restart == [False]
    assert gw_commands.main(["cpa", "fingerprint", "--no-restart"]) == 0
    assert seen_restart == [False, False]


def test_cpa_keys_defaults_spec_and_env_file_from_cpa_settings(tmp_path: Path, monkeypatch, capsys) -> None:
    priv = tmp_path / "private"
    cpa_dir = priv / "cpa"
    cpa_dir.mkdir(parents=True)
    (cpa_dir / "aistudio-group.json").write_text(json.dumps({
        "base_url": "http://127.0.0.1:2048", "levels": ["low", "medium", "high", "xhigh", "max"],
        "models": ["model-one"],
    }))
    (cpa_dir / "vertex-api.json").write_text(json.dumps({
        "base_url": "http://127.0.0.1:19000/anthropic", "levels": ["low", "medium", "high", "xhigh", "max"],
        "models": [{"name": "vertex/m-big", "alias": "m-big", "sources": ["aistudio/m-big"]}],
        "routes": {"high-reasoning": "m-big", "reasoning": "m-big",
                   "general-strong": "m-big", "general-fast": "m-big"},
    }))
    data_root = tmp_path / "docker-data"
    env_file = data_root / "aistudio2api" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("PROXY_API_KEY=proxy_1234567890abcdef\n")
    env_file.chmod(0o600)
    cfg = priv / "cpa.yaml"
    cfg.write_text(f"docker_data_root: {data_root}\n")
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\napi-keys:\n    claude: []\n")

    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.delenv("AISTUDIO_ENVFILE", raising=False)
    monkeypatch.delenv("DOCKER_DATA_ROOT", raising=False)

    assert keys_mod.main(["aistudio", "--conf", str(conf), "--offline"]) == 0
    assert "proxy_1234567890abcdef" in conf.read_text()
    assert keys_mod.main(["vertex", "--conf", str(conf), "--status"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["present"] is False


def test_gemini_web_cpa_keys_lifecycle(tmp_path: Path, monkeypatch, capsys) -> None:
    from mpgateway import commands

    spec = {"base_url": "http://127.0.0.1:8007", "levels": ["max", "xhigh", "high", "medium", "low"],
            "models": ["gemini-helium", "gemini-neon"]}
    specs = tmp_path / "cpa"
    specs.mkdir()
    (specs / "gemini-web-group.json").write_text(json.dumps(spec))
    data_root = tmp_path / "data"
    env_file = data_root / "gemini-web2api" / ".env"
    env_file.parent.mkdir(parents=True)
    key = "proxy_fixture_" + "a" * 16
    env_file.write_text(f"PROXY_API_KEY={key}\n")
    env_file.chmod(0o644)
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\napi-keys:\n    claude: []\n")
    before = conf.read_text()
    settings = tmp_path / "cpa.yaml"
    settings.write_text(f"cpa_conf: {conf}\ndocker_data_root: {data_root}\n")
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(settings))
    monkeypatch.delenv("GEMINI_WEB_ENVFILE", raising=False)
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    args = ["cpa-keys", "gemini-web", "--offline"]

    assert commands.main(args) == 2
    assert "PermissionError" in capsys.readouterr().err
    assert conf.read_text() == before
    env_file.chmod(0o600)
    assert commands.main(args) == 0
    assert key not in capsys.readouterr().out
    (group,) = yaml.safe_load(conf.read_text())["api-keys"]["claude"]
    assert group == {"name": "gemini-web", "prefix": "gemini-web", "base-url": spec["base_url"],
                     "disable-cooling": True, "request-retry": 0, "keys": [{"api-key": key}],
                     "models": [{"name": name, "thinking": {"levels": spec["levels"]}} for name in spec["models"]]}
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    env_file.unlink()  # Inspection and clear must not resolve credentials.
    assert commands.main([*args, "--status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "present": True, "key_count": 1, "fingerprints": [keys_mod.key_fingerprint(key)],
    }
    assert commands.main([*args, "--clear"]) == 0
    assert key not in capsys.readouterr().out
    assert commands.main([*args, "--status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"present": False, "key_count": 0, "fingerprints": []}


@pytest.mark.parametrize(("group", "env_var", "subdir"), [
    ("aistudio", "AISTUDIO_ENVFILE", "aistudio2api"), ("gemini-web", "GEMINI_WEB_ENVFILE", "gemini-web2api"),
])
def test_web_bridge_env_file_defaults(group: str, env_var: str, subdir: str, tmp_path: Path) -> None:
    from mpgateway.cpa import CpaSettings

    root = tmp_path / "configured"
    fallback = tmp_path / "fallback"
    explicit = tmp_path / "override.env"
    assert keys_mod.default_web_bridge_env_file(group, {"DOCKER_DATA_ROOT": str(fallback)},
                                                 settings=CpaSettings(docker_data_root=root)) == root / subdir / ".env"
    assert keys_mod.default_web_bridge_env_file(group, {"DOCKER_DATA_ROOT": str(fallback)}) == fallback / subdir / ".env"
    assert keys_mod.default_web_bridge_env_file(group, {env_var: f" {explicit} "},
                                                 settings=CpaSettings(docker_data_root=root)) == explicit
    assert keys_mod.default_web_bridge_env_file(group, {}) is None


@pytest.mark.parametrize(("group", "error"), [("aistudio", "aistudio"), ("gemini-web", "gemini_web")])
def test_web_bridge_validator_rejects_unknown_levels(group: str, error: str) -> None:
    with pytest.raises(keys_mod.CpaConfigError, match=rf"^invalid_{error}_levels$"):
        keys_mod.validate_web_bridge_spec({"base_url": "http://localhost", "levels": ["invalid"],
                                           "models": ["test-model"]}, group=group)


def test_gateway_cpa_phases_commands_and_wrapper_manifest(tmp_path: Path, monkeypatch, capsys) -> None:
    from types import SimpleNamespace
    from mpgateway import __main__ as gw_main
    from mpgateway import commands as gw_commands
    from mpgateway import manifest as gw_manifest
    from mpgateway.cpa import phases as cpa_phases

    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF)
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(
        f"cpa_conf: {conf}\ncpa_auth_dir: {tmp_path / 'auth'}\n"
        f"cpa_declaration: {tmp_path / 'decl.json'}\ncpa_status: {tmp_path / 'status.json'}\n"
        f"cpa_policy: {tmp_path / 'policy.json'}\nhomebrew_prefix: {tmp_path / 'brew'}\n"
    )
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.setenv("MPGATEWAY_STATE_DIR", str(tmp_path / "state"))
    profile = SimpleNamespace(services=[], machine=None)

    assert cpa_phases.run_cpa_session_phase(profile, dry_run=False)["status"] == "changed"
    assert "x-opencode-session" in conf.read_text()
    assert cpa_phases.run_cpa_session_phase(profile, dry_run=False)["status"] == "ok"
    assert cpa_phases.run_cpa_overrides_phase(profile, dry_run=False)["status"] in ("ok", "changed")
    assert json.loads((tmp_path / "status.json").read_text())["overrides"] == {}
    assert cpa_phases.run_cpa_overrides_agent_phase(profile, dry_run=False)["status"] == "skipped"
    (tmp_path / "auth").mkdir()
    assert cpa_phases.run_cpa_overrides_agent_phase(profile, dry_run=False)["status"] == "failed"
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        cpa_phases,
        "install_cpa_service",
        lambda profile, suffix, check=False, runner=None: seen.append((suffix, check)) or ("changed", "installed"),
    )
    assert cpa_phases.run_cpa_overrides_agent_phase(profile, dry_run=True)["status"] == "changed"
    assert seen == [("cpa-overrides", True)]
    assert cpa_phases.run_sweep_leftovers_phase(profile, dry_run=True)["status"] == "ok"
    assert gw_commands.macctl_command(profile, "cpa-sweep-leftovers", ["--check"]) == 0
    assert gw_commands.macctl_command(profile, "cpa-overrides", ["install"]) == 2
    assert gw_commands.macctl_command(profile, "cpa-session", ["--check"]) == 0
    capsys.readouterr()

    # --wrapper-manifest works in both ucp-ctl (commands.main) and python -m mpgateway (__main__.main).
    wm = gw_manifest.wrapper_manifest()
    assert wm["schema_version"] == 1 and wm["name"] == "gateway" and wm["package"] == "mpgateway"
    cmd_names = {c["name"] for c in wm["cli"]["commands"]}
    assert "gemini-web" in next(c["usage"] for c in wm["cli"]["commands"] if c["name"] == "cpa-keys")
    assert {"cpa", "cpa-session", "cpa-overrides", "cpa-sweep-leftovers", "claude-features", "agy-features", "agy-gate", "codex-features", "model-context"} <= cmd_names
    assert gw_commands.main(["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out) == wm
    assert gw_main.main(["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out) == wm


def test_s50_run_fingerprint_step_honors_cpa_fp_no_restart_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """S-50: CPA_FP_NO_RESTART=1 suppresses CPA restart in run_fingerprint_step."""
    from mpgateway.cpa import CpaSettings, phases as cpa_phases

    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF, encoding="utf-8")
    seen_restart: list[bool] = []
    monkeypatch.setattr(
        fp_mod,
        "run",
        lambda *a, restart=True, **k: seen_restart.append(restart) or 0,
    )
    settings = CpaSettings(cpa_conf=conf)

    monkeypatch.setenv("CPA_FP_NO_RESTART", "1")
    res_no_args = cpa_phases.run_fingerprint_step(settings, dry_run=False)
    assert res_no_args["exit_code"] == 0
    res_with_args = cpa_phases.run_fingerprint_step(settings, dry_run=False, extra_args=["--conf", str(conf)])
    assert res_with_args["exit_code"] == 0
    assert seen_restart == [False, False]

    monkeypatch.delenv("CPA_FP_NO_RESTART", raising=False)
    res_default = cpa_phases.run_fingerprint_step(settings, dry_run=False)
    assert res_default["exit_code"] == 0
    assert seen_restart == [False, False, True]


def test_s51_sync_header_defaults_rollback_restores_original_on_mismatch_and_corrupt_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S-51: readback mismatch or corrupt readback restores original text without DigestMismatchError."""
    fp = {"ua": "claude-cli/2.1.334 (external, cli)", "pkg": "0.81.0", "rt": "24.3.0"}

    # Case 1: file on disk differs from updated (e.g. concurrent overwrite to stale values).
    conf1 = tmp_path / "conf1.yaml"
    conf1.write_text(V8_CONF, encoding="utf-8")
    real_write = fp_mod.write_config
    calls: list[tuple[str, str]] = []

    def tamper_first_write(path: Path, original: str, updated: str) -> None:
        calls.append((original, updated))
        if len(calls) == 1:
            real_write(path, original, updated)
            # Simulate a tampered/mismatched readback after write.
            path.write_text(updated.replace("0.81.0", "0.00.0"), encoding="utf-8")
            return
        real_write(path, original, updated)

    monkeypatch.setattr(fp_mod, "write_config", tamper_first_write)
    with pytest.raises(cpa_config.CpaConfigError, match="read_back_mismatch"):
        fp_mod.sync_header_defaults(conf1, fp)
    assert conf1.read_text(encoding="utf-8") == V8_CONF
    assert len(calls) == 2

    # Case 2: readback fails locate_scalars (CpaConfigError) -> still rolls back cleanly.
    conf2 = tmp_path / "conf2.yaml"
    conf2.write_text(V8_CONF, encoding="utf-8")
    calls2: list[int] = []

    def corrupt_first_write(path: Path, original: str, updated: str) -> None:
        calls2.append(1)
        if len(calls2) == 1:
            real_write(path, original, updated)
            path.write_text("config-version: 8\n", encoding="utf-8")
            return
        real_write(path, original, updated)

    monkeypatch.setattr(fp_mod, "write_config", corrupt_first_write)
    with pytest.raises(cpa_config.CpaConfigError, match="read_back_mismatch"):
        fp_mod.sync_header_defaults(conf2, fp)
    assert conf2.read_text(encoding="utf-8") == V8_CONF
    assert len(calls2) == 2


def test_s52_sync_baseline_writes_mode_0644_preserving_inode(tmp_path: Path) -> None:
    """S-52: claude-baseline.json is written mode 0644 (readable by non-root UID 65532 container)."""
    baseline = tmp_path / "claude-baseline.json"
    fp1 = {"ua": "claude-cli/2.1.334 (external, cli)", "pkg": "0.81.0", "rt": "24.3.0"}
    assert fp_mod.sync_baseline(baseline, fp1, today="2026-12-07") == "wrote"
    assert stat.S_IMODE(baseline.stat().st_mode) == 0o644
    ino = baseline.stat().st_ino

    fp2 = {"ua": "claude-cli/2.1.335 (external, cli)", "pkg": "0.82.0", "rt": "24.4.0"}
    assert fp_mod.sync_baseline(baseline, fp2, today="2026-12-07") == "wrote"
    assert baseline.stat().st_ino == ino
    assert stat.S_IMODE(baseline.stat().st_mode) == 0o644


def test_cpa_owned_yaml_preserves_comments_and_refuses_duplicate_keys_without_secret_leaks() -> None:
    """Row #3: owned_yaml_edit preserves comments/outside bytes, supports flow rewrite, refuses duplicate/ambiguous YAML."""
    secret = "sk" + "-ant-test-do-not-echo-1234567890"
    commented = (
        "# top comment\n"
        "config-version: 8\n"
        "api-keys:\n"
        "    # codex comment\n"
        "    codex:\n"
        "        # foreign comment\n"
        '        - name: "hand-written"\n'
        '          prefix: "other"\n'
        "          keys:\n"
        f'            - api-key: "{secret}"\n'
        "    claude: [{\"name\": \"foreign\", \"keys\": [{\"api-key\": \"sk-foreign\"}]}]\n"
        "# tail comment\n"
    )
    # 1) Adding openai group keeps foreign codex group, comments, and unrelated lines byte-identical.
    edited = keys_mod.apply_group(commented, keys_mod.openai_profile(), "sk-" + "z" * 32)
    assert "# top comment\n" in edited
    assert "# foreign comment\n" in edited
    assert "# tail comment\n" in edited
    assert secret in edited
    assert [g["name"] for g in yaml.safe_load(edited)["api-keys"]["codex"]] == ["hand-written", "openai-api"]

    # 2) Claude profile has rewrite_flow=True: rewrites flow list preserving foreign entry.
    edited_cl = keys_mod.apply_group(commented, keys_mod.claude_profile(), "sk" + "-ant-" + "y" * 24)
    assert [g["name"] for g in yaml.safe_load(edited_cl)["api-keys"]["claude"]] == ["foreign", "claude-api"]

    # 3) Duplicate keys are refused without leaking any secret value in the error message.
    dup = f'config-version: 8\napi-keys:\n  codex: []\n  codex:\n    - name: x\n      keys: [{{api-key: "{secret}"}}]\n'
    with pytest.raises(cpa_config.CpaConfigError) as exc_info:
        keys_mod.apply_group(dup, keys_mod.openai_profile(), "sk-" + "z" * 32)
    assert secret not in str(exc_info.value)


def test_cpa_observed_models_settle_unifies_probe_and_timeout(tmp_path: Path) -> None:
    """Row #38: observed_models reuses one client/key across settle probes and distinguishes unknown vs empty."""
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF, encoding="utf-8")
    calls = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["authorization"] == "Bearer client-key-1"
        if calls == 1:
            return httpx.Response(503)
        if calls == 2:
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": [{"id": "openai-api/gpt-5"}]})

    transport = httpx.MockTransport(flaky_handler)
    sleeps: list[float] = []
    ids, ok = cpa_sync.observed_models(
        V8_CONF, "http://127.0.0.1:8317",
        accept=lambda obs: obs is not None and any(m.startswith("openai-api/") for m in obs),
        settle_s=5.0, transport=transport, sleep=sleeps.append, interval_s=0.1,
    )
    assert ok is True and ids == {"openai-api/gpt-5"} and calls == 3 and len(sleeps) == 2

    # Missing client key returns (None, False) with zero HTTP calls.
    no_key_calls = 0
    ids_none, ok_none = cpa_sync.observed_models(
        "config-version: 8\n", "http://127.0.0.1:8317",
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError("unexpected call"))),
    )
    assert ids_none is None and ok_none is False and no_key_calls == 0


def test_cpa_apply_log_retention_and_sync_convergence(tmp_path: Path) -> None:
    """Declarative observability.logs.logs-max-total-size-mb writes native YAML int, preserves comments/inode, and rejects conflicts."""
    from mpgateway.cpa import CpaSettings, load_cpa_settings_file
    from mpgateway.cpa import phases as cpa_phases

    # 1) Missing observability block -> created cleanly with native int, idempotent on second call.
    edited = cpa_config.apply_log_retention(V8_CONF, 128)
    parsed = yaml.safe_load(edited)
    assert parsed["observability"]["logs"]["logs-max-total-size-mb"] == 128
    assert type(parsed["observability"]["logs"]["logs-max-total-size-mb"]) is int
    assert cpa_config.apply_log_retention(edited, 128) == edited

    # 2) Existing observability.logs with quoted string "128" or 0 -> rewritten to native int without touching sibling keys/comments.
    with_obs = (
        "# header\n"
        "config-version: 8\n"
        "observability:\n"
        "  logs:\n"
        "    # keep comment\n"
        "    logging-to-file: true\n"
        '    logs-max-total-size-mb: "128"\n'
        "    error-logs-max-files: 10\n"
    )
    fixed = cpa_config.apply_log_retention(with_obs, 128)
    assert fixed != with_obs
    assert "# keep comment\n" in fixed
    assert "    logs-max-total-size-mb: 128\n" in fixed
    assert yaml.safe_load(fixed)["observability"]["logs"]["logging-to-file"] is True
    assert cpa_config.apply_log_retention(fixed, 128) == fixed

    # 3) Existing observability without logs (or null logs) -> inserts logs block cleanly.
    obs_no_logs = "config-version: 8\nobservability:\n  pprof:\n    enable: false\n"
    added_logs = cpa_config.apply_log_retention(obs_no_logs, 64)
    assert yaml.safe_load(added_logs)["observability"]["logs"]["logs-max-total-size-mb"] == 64
    assert yaml.safe_load(added_logs)["observability"]["pprof"]["enable"] is False
    obs_null_logs = "config-version: 8\nobservability:\n  logs:\n"
    filled_null = cpa_config.apply_log_retention(obs_null_logs, 64)
    assert yaml.safe_load(filled_null)["observability"]["logs"]["logs-max-total-size-mb"] == 64

    # 4) Rejects non-v8, legacy top-level conflict, and invalid types/negatives.
    with pytest.raises(cpa_config.CpaConfigError, match="cpa_config_not_v8"):
        cpa_config.apply_log_retention("logging-to-file: true\n", 128)
    with pytest.raises(cpa_config.CpaConfigError, match="legacy_logs_max_total_size_mb_conflict"):
        cpa_config.apply_log_retention("config-version: 8\nlogs-max-total-size-mb: 0\n", 128)
    for bad in (-1, True, "128"):
        with pytest.raises(cpa_config.CpaConfigError, match="invalid_logs_max_total_size_mb"):
            cpa_config.apply_log_retention(V8_CONF, bad)  # type: ignore[arg-type]

    # 5) CpaSettings strict validation & phases flag serialization.
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text("cpa_logs_max_total_size_mb: 128\n", encoding="utf-8")
    loaded = load_cpa_settings_file(cfg)
    assert loaded.cpa_logs_max_total_size_mb == 128
    assert "--logs-max-total-size-mb" in cpa_phases.cpa_sync_flags(loaded)
    with pytest.raises(ValueError):
        CpaSettings(cpa_logs_max_total_size_mb=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CpaSettings(cpa_logs_max_total_size_mb=-5)

    # 6) End-to-end cpa_sync --check, apply (inode preserved, mode 0600), and idempotent no-write rerun.
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8_CONF, encoding="utf-8")
    os.chmod(conf, 0o600)
    ino_before = conf.stat().st_ino
    auth = tmp_path / "auth"
    auth.mkdir()
    decl = tmp_path / "decl.json"
    status = tmp_path / "status.json"
    policy = tmp_path / "policy.json"
    mgmt = tmp_path / "mgmt.env"
    base_argv = [
        "--conf", str(conf), "--auth-dir", str(auth), "--declaration", str(decl),
        "--status-file", str(status), "--policy", str(policy), "--management-env", str(mgmt),
        "--logs-max-total-size-mb", "128", "--settle", "0",
    ]
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []}))

    lines: list[tuple[str, bool]] = []
    args_check = cpa_sync.build_parser(env={}).parse_args(["--check", *base_argv])
    assert cpa_sync.run(args_check, out=lambda s, e: lines.append((s, e)), transport=transport) == 0
    assert any("logs-max-total-size-mb=128" in s for s, _ in lines)
    assert conf.read_text(encoding="utf-8") == V8_CONF

    lines.clear()
    args_apply = cpa_sync.build_parser(env={}).parse_args(base_argv)
    assert cpa_sync.run(args_apply, out=lambda s, e: lines.append((s, e)), transport=transport) == 0
    assert conf.stat().st_ino == ino_before
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    assert yaml.safe_load(conf.read_text(encoding="utf-8"))["observability"]["logs"]["logs-max-total-size-mb"] == 128
    assert any("updated observability.logs.logs-max-total-size-mb to 128" in s for s, _ in lines)

    mtime_after = conf.stat().st_mtime_ns
    lines.clear()
    assert cpa_sync.run(args_apply, out=lambda s, e: lines.append((s, e)), transport=transport) == 0
    assert conf.stat().st_mtime_ns == mtime_after
    assert not any("updated observability.logs.logs-max-total-size-mb" in s for s, _ in lines)

    # 7) A log cap that cannot be applied is reported but never blocks the token refresh in the same run.
    conf.write_text(V8_CONF + "logs-max-total-size-mb: 0\n", encoding="utf-8")
    _auth_file(auth, "codex-a.json", account_id="acct-1", plan="plus", token="fresh", exp=int(time.time()) + 86400)
    decl.write_text(json.dumps(_decl({"codex/gpt-reserve": _reserve()})), encoding="utf-8")
    lines.clear()
    assert cpa_sync.run(args_apply, out=lambda s, e: lines.append((s, e)), transport=transport) == 0
    written = yaml.safe_load(conf.read_text(encoding="utf-8"))
    assert any(g["name"].startswith("cpa-upstream-overrides:") for g in written["api-keys"]["codex"])
    assert "observability" not in written
    assert ("CPA log retention: not applied (log_retention:legacy_logs_max_total_size_mb_conflict).", True) in lines
    assert json.loads(status.read_text(encoding="utf-8"))["error"].startswith("log_retention:")
