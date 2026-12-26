"""Registry, child plan, credential profile and public name tests. No Google, Keychain or Colab access."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from types import SimpleNamespace

import pytest

from colab_testkit import FAKE_ADC, acct, registry_file
from mpcolab.plan import PYTHON_FLAGS, child_pythonpath, cli_plan, ssh_cli_args
from mpcolab.profiles import digest, import_verified_adc, load_fixed_credentials, verify_profile
from mpcolab.slots import (AccountError, Registry, load_registry, next_slot, registry_from_dict,
                           save_registry, serialize)
from mpcolab.tool_names import PUBLIC_NAMES, public_description
from mpcolab.upstream import upstream_server


def test_generic_registry_n_accounts_and_explicit_default(tmp_path):
    accounts = tuple(acct(tmp_path, f"a{i}") for i in range(5))
    registry = load_registry(registry_file(tmp_path, accounts, "a3", "a0"))
    assert tuple(a.account_id for a in registry.accounts) == tuple(a.account_id for a in accounts)
    assert registry.resolve().account_id == "a3"
    assert registry.legacy_account == "a0"
    assert registry.resolve("a4").account_id == "a4"
    with pytest.raises(AccountError, match="unknown"):
        registry.resolve("foreign")


def test_slot_roundtrip_keeps_legacy_identity_paths_and_explicit_numbers(tmp_path):
    legacy = acct(tmp_path, "legacy", "oauth2")
    explicit = replace(acct(tmp_path, "later"), slot=7)
    third = acct(tmp_path, "third")
    first = serialize(Registry((legacy, explicit, third), "legacy", "legacy"))
    restored = registry_from_dict(json.loads(json.dumps(first)))
    assert serialize(restored) == first
    assert restored.retired_slots == () and "retired_slots" not in first
    assert restored.slot_ids() == (1, 7, 2)
    assert next_slot(restored) == 3
    assert restored.resolve_slot(1).account_id == "legacy"
    assert restored.resolve_slot("slot-1").sessions == legacy.sessions
    assert restored.resolve_slot(1).home == legacy.home
    assert restored.default_account == "legacy" and restored.legacy_account == "legacy"


def test_registry_missing_unsafe_duplicate_and_ambiguous(tmp_path):
    with pytest.raises(AccountError, match="not configured"):
        load_registry(env={"HOME": str(tmp_path / "unconfigured-home")})
    a, b = acct(tmp_path, "one"), acct(tmp_path, "two")
    with pytest.raises(AccountError, match="multiple"):
        Registry((a, b)).resolve()
    with pytest.raises(AccountError, match="unique"):
        Registry((a, a))
    with pytest.raises(AccountError, match="share"):
        Registry((a, replace(b, sessions=a.sessions)))
    path = registry_file(tmp_path, (a,))
    assert tuple(a.account_id for a in load_registry(path).accounts) == ("one",)  # Control: the same file loads at 0600.
    path.chmod(0o644)
    with pytest.raises(AccountError, match="0600"):
        load_registry(path)
    path.chmod(0o600)
    link = tmp_path / "linked.json"
    link.symlink_to(path)
    with pytest.raises(AccountError, match="non-symlink"):
        load_registry(link)


def test_state_paths_inside_source_trees_are_refused(tmp_path):
    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    inside = acct(repo, "one")
    with pytest.raises(AccountError, match="outside source trees"):
        load_registry(registry_file(tmp_path, (inside,)))
    outside = acct(tmp_path, "one")
    assert load_registry(registry_file(tmp_path, (outside,))).resolve().home == outside.home


def test_save_registry_is_private_atomic_and_revalidates(tmp_path):
    registry_path = tmp_path / "private" / "registry.json"
    save_registry(registry_path, Registry((acct(tmp_path, "one"),)))
    assert registry_path.stat().st_mode & 0o777 == 0o600
    assert registry_path.parent.stat().st_mode & 0o777 == 0o700
    assert json.loads(registry_path.read_text())["accounts"][0]["slot"] == 1
    registry_path.write_text("{}")
    with pytest.raises(AccountError):
        save_registry(registry_path, Registry((acct(tmp_path, "one"),)))  # An invalid existing file is not clobbered.
    assert registry_path.read_text() == "{}"


def test_cli_environment_is_fixed_and_parent_unchanged(tmp_path):
    a = acct(tmp_path)
    before = dict(os.environ)
    inherited = {"HOME": "/host", "GOOGLE_APPLICATION_CREDENTIALS": "/wrong", "GOOGLE_CLOUD_PROJECT": "wrong",
                 "COLAB_MCP_AUTH": "oauth2", "COLAB_BIN": "/wrong", "PATH": os.environ["PATH"],
                 "PYTHONPATH": "/caller/injected", "XDG_CONFIG_HOME": "/host/.config",
                 "COLAB_ACCOUNTS_FILE": str(tmp_path / "registry.json")}
    argv, env = cli_plan(a, ["sessions"], inherited)
    assert argv[1:3] == list(PYTHON_FLAGS) == ["-B", "-P"]
    assert argv[3:5] == ["-m", "mpcolab.account_exec"]
    assert argv[-3:] == ["one", "--", "sessions"]
    assert env["HOME"] == str(a.home)
    assert env["XDG_CONFIG_HOME"] == str(a.home / ".config")
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == str(a.adc)
    assert "GOOGLE_CLOUD_PROJECT" not in env
    assert env["COLAB_MCP_AUTH"] == "adc" and env["COLAB_BIN"] == str(a.cli)
    assert env["COLAB_ACCOUNTS_FILE"] == inherited["COLAB_ACCOUNTS_FILE"]
    assert env["PYTHONPATH"] == child_pythonpath() and "/caller/injected" not in env["PYTHONPATH"]
    assert dict(os.environ) == before
    oauth = acct(tmp_path, "keychain", "oauth2")
    _, oauth_env = cli_plan(oauth, ["sessions"], inherited)
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in oauth_env


@pytest.mark.parametrize("args", [["--auth", "oauth2", "sessions"], ["sessions", "--config=/wrong"],
                                  ["sessions", "--auth", "oauth2"], ["sessions", "-c/wrong"],
                                  ["sessions", "--client-oauth-config", "/x"]])
def test_cli_global_overrides_rejected(tmp_path, args):
    with pytest.raises(AccountError):
        cli_plan(acct(tmp_path), args, {"COLAB_ACCOUNTS_FILE": "/offline/registry.json"})


def test_adc_import_requires_observed_identity_even_if_json_claims_email(tmp_path):
    a = acct(tmp_path)
    source = tmp_path / "source.json"
    data = {**FAKE_ADC, "email": "expected@example.test"}
    source.write_text(json.dumps(data))
    source.chmod(0o600)
    with pytest.raises(AccountError, match="does not match"):
        import_verified_adc(a, source, "expected@example.test",
                            identity_transport=lambda d: {"email_verified": True, "email": "other@example.test"})
    assert not a.adc.exists()
    import_verified_adc(a, source, "expected@example.test",
                        identity_transport=lambda d: {"email_verified": True, "email": "expected@example.test"})
    verify_profile(a)
    assert a.adc.stat().st_mode & 0o777 == 0o600
    with pytest.raises(AccountError, match="refusing to overwrite"):
        import_verified_adc(a, source, None,
                            identity_transport=lambda d: {"email_verified": True, "email": "x@example.test"})
    data["refresh_token"] = "changed"
    a.adc.write_text(json.dumps(data))
    with pytest.raises(AccountError, match="receipt"):
        verify_profile(a)


def test_adc_backend_never_falls_through_to_host_discovery(tmp_path, monkeypatch):
    import google.auth
    from google.oauth2.credentials import Credentials
    a = acct(tmp_path, "one")
    a.adc.write_text(json.dumps(FAKE_ADC))
    a.adc.chmod(0o600)
    receipt = a.adc.with_suffix(".identity.json")
    receipt.write_text(json.dumps({"adc_sha256": digest(FAKE_ADC), "account_id": "one",
                                   "verified_email": "one@example.test", "email_verified": True}))
    receipt.chmod(0o600)
    discoveries, refreshes = [], []

    def forbidden_discovery(*args, **kwargs):
        discoveries.append(True)
        raise AssertionError("host ADC discovery called")

    def offline_refresh(request):
        refreshes.append(True)
        raise RuntimeError("synthetic refresh failure")

    monkeypatch.setattr(google.auth, "default", forbidden_discovery)
    monkeypatch.setattr(Credentials, "from_authorized_user_info",
                        lambda info: SimpleNamespace(valid=False, refresh=offline_refresh))
    with pytest.raises(AccountError, match="unavailable"):
        load_fixed_credentials(a)
    assert refreshes == [True]
    assert discoveries == []
    a.adc.unlink()
    with pytest.raises(AccountError, match="missing"):
        load_fixed_credentials(a)
    assert discoveries == []


def _ssh_account(tmp_path, identity=None):
    home = tmp_path / "isolated-home"
    home.mkdir(mode=0o700, exist_ok=True)
    return acct(tmp_path, "slot-2", slot=2, ssh_identity=identity)


def test_identity_is_shared_by_bridge_plan_and_ssh_head_without_changing_auth(tmp_path):
    identity = tmp_path / "host-ssh" / "a key%file"
    identity.parent.mkdir()
    identity.touch(mode=0o600)
    a = _ssh_account(tmp_path, identity)
    inherited = {"COLAB_ACCOUNTS_FILE": str(tmp_path / "registry.json"),
                 "HOME": "/host", "GOOGLE_APPLICATION_CREDENTIALS": "/wrong"}
    args = ["ssh", "--proxy-mode", "-s", "same"]
    before = list(args)
    argv, env = cli_plan(a, args, inherited)
    assert args == before
    assert argv[-2:] == ["--identity", str(identity)]
    assert env["HOME"] == str(a.home)
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == str(a.adc)
    assert ssh_cli_args(a, argv[argv.index("--") + 1:]).count("--identity") == 1


def test_explicit_identity_override_and_remote_payload_are_not_reinterpreted(tmp_path):
    a = _ssh_account(tmp_path, tmp_path / "default-key")
    args = ["ssh", "-s", "same", "--identity", "/another/key", "--", "echo", "--identity", "payload"]
    assert ssh_cli_args(a, args) == args
    args = ["ssh", "-s", "same", "--", "echo", "--identity", "payload"]
    assert ssh_cli_args(a, args) == ["ssh", "-s", "same", "--identity", str(a.ssh_identity),
                                     "--", "echo", "--identity", "payload"]
    for flags in (["--identity", "relative"], ["-i", "~/key"], ["--identity"], ["-i/a", "--identity=/b"]):
        with pytest.raises(AccountError):
            ssh_cli_args(a, ["ssh", "-s", "same", *flags])


def test_missing_identity_preserves_plain_and_non_ssh_commands(tmp_path):
    a = _ssh_account(tmp_path)
    assert ssh_cli_args(a, ["ssh", "-s", "same"]) == ["ssh", "-s", "same"]
    assert ssh_cli_args(a, ["exec", "-s", "same", "-f", "/probe.py"]) == ["exec", "-s", "same", "-f", "/probe.py"]


def test_official_public_key_resolution_uses_bound_host_key_not_isolated_home(tmp_path, monkeypatch):
    ssh = pytest.importorskip("colab_cli.commands.ssh")
    a = _ssh_account(tmp_path)
    assert not (a.home / ".ssh").exists()
    monkeypatch.setenv("HOME", str(a.home))
    with pytest.raises(BaseException) as missing:
        ssh._resolve_pubkey(None)
    assert getattr(missing.value, "exit_code", None) == 2
    private = tmp_path / "host-ssh" / "host-key"
    private.parent.mkdir()
    private.touch(mode=0o600)
    private.with_suffix(".pub").write_text("ssh-ed25519 OFFLINE-FIXTURE test")
    a = replace(a, ssh_identity=private)
    command = ssh_cli_args(a, ["ssh", "--proxy-mode", "-s", "same"])
    assert ssh._resolve_pubkey(command[command.index("--identity") + 1]) == "ssh-ed25519 OFFLINE-FIXTURE test"
    assert not (a.home / ".ssh").exists()


def test_actual_upstream_catalog_has_complete_unique_mapping():
    pytest.importorskip("colab_cli_mcp")
    tools = asyncio.run(upstream_server().mcp.list_tools())
    assert all(t.name in PUBLIC_NAMES for t in tools)
    names = [PUBLIC_NAMES[t.name] for t in tools] + ["list_slots"]
    assert len(names) == len(set(names)) == 43
    assert all(not name.startswith("colab_") for name in names)
    for tool in tools:
        assert "colab_" not in public_description(tool.description)
    assert PUBLIC_NAMES["colab_new"] == "create_runtime"
    assert PUBLIC_NAMES["colab_sessions"] == "list_runtimes"
