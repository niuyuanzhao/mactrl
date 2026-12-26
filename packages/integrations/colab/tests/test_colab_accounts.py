"""Slot manager CLI and account adapter tests. No browser, Keychain, Google, Colab or real credential access."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from colab_testkit import FAKE_ADC, authorize_offline, child_env
from mpcolab import account_cli, connect as onboarding, profiles
from mpcolab.account_cli import main, run
from mpcolab.profiles import verify_profile
from mpcolab.slots import Account, AccountError, Registry, load_registry, save_registry, try_exclusive_lock

OFFLINE_CLI = Path("/offline/colab")


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    # Host SSH discovery and default registry paths must stay inside the test directory.
    home = tmp_path / "host-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("COLAB_ACCOUNTS_FILE", raising=False)
    monkeypatch.delenv("COLAB_CLI", raising=False)
    return home


def unauthorized_slot(tmp_path, slot):
    """The layout connect allocates, before any authorization (no credential files)."""
    root = tmp_path / f"slot-{slot}"
    root.mkdir(mode=0o700)
    (root / "home").mkdir(mode=0o700)
    return Account(f"slot-{slot}", "adc", root / "home", root / "home/.config/colab-cli/sessions.json",
                   root / "keepalive", OFFLINE_CLI, root / "authorized_user.json", slot=slot)


def write_registry(registry, accounts, default=None, legacy=None):
    save_registry(registry, Registry(tuple(accounts), default, legacy))


def connect(registry, authorize):
    return onboarding.connect(registry, colab_cli=OFFLINE_CLI, authorize=authorize)


def test_list_keychain_slot_and_unauthorized_adc_slot_without_authenticating(tmp_path, capsys):
    registry = tmp_path / "registry.json"
    home = tmp_path / "legacy-home"
    keychain = Account("legacy", "oauth2", home, home / "sessions.json", tmp_path / "legacy/keepalive",
                       OFFLINE_CLI, slot=1)
    write_registry(registry, (keychain, unauthorized_slot(tmp_path, 2)), "slot-2", "legacy")
    data = load_registry(registry)
    assert tuple(account.account_id for account in data.accounts) == ("legacy", "slot-2")
    assert data.default_account == "slot-2" and data.legacy_account == "legacy"
    capsys.readouterr()
    expected = {"slots": [{"slot": 1, "auth": "oauth2", "connected": True},
                          {"slot": 2, "auth": "adc", "connected": False}], "default_slot": 2}
    for command in ("list", "accounts"):
        assert main(["--registry", str(registry), command]) == 0
        assert json.loads(capsys.readouterr().out) == expected


def test_import_adc_refuses_overwrite_and_uses_observed_identity(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    account = unauthorized_slot(tmp_path, 1)
    write_registry(registry, (account,))
    src = tmp_path / "source.json"
    src.write_text(json.dumps({**FAKE_ADC, "email": "a@example.test"}))
    src.chmod(0o600)

    def offline_identity(data):
        raise AccountError("synthetic identity check failure")

    monkeypatch.setattr(onboarding, "google_identity", offline_identity)
    with pytest.raises(AccountError):
        main(["--registry", str(registry), "import-adc", "--slot", "1",
              "--expected-email", "a@example.test", "--adc", str(src)])
    assert not account.adc.exists()  # No fallback to the email claim inside the file.
    monkeypatch.setattr(onboarding, "google_identity", lambda d: {"email_verified": True, "email": "a@example.test"})
    assert main(["--registry", str(registry), "import-adc", "--slot", "1",
                 "--expected-email", "a@example.test", "--adc", str(src)]) == 0
    verify_profile(account)


def _two_adc_slots(tmp_path):
    """Slot 1 fully verified offline; slot 2 has an ADC file but no identity receipt."""
    registry = tmp_path / "registry.json"
    write_registry(registry, (unauthorized_slot(tmp_path, 1), unauthorized_slot(tmp_path, 2)))
    reg = load_registry(registry)
    authorize_offline(reg.resolve_slot(1))
    bare = reg.resolve_slot(2).adc
    bare.write_text(json.dumps(FAKE_ADC))
    bare.chmod(0o600)
    return registry


def test_validate_runs_verify_profile_and_fails_an_unverified_slot(tmp_path, capsys):
    registry = _two_adc_slots(tmp_path)
    capsys.readouterr()
    assert main(["--registry", str(registry), "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(s["slot"], s["connected"]) for s in listed["slots"]] == [(1, True), (2, False)]
    assert main(["--registry", str(registry), "validate"]) == 1
    rows = json.loads(capsys.readouterr().out)["slots"]
    assert rows[0]["verified"] is True and "error" not in rows[0]
    assert rows[1]["verified"] is False
    assert rows[1]["error"] == "credential profile is missing or invalid"


def test_validate_calls_the_verify_function(tmp_path, capsys, monkeypatch):
    registry = _two_adc_slots(tmp_path)
    seen = []
    monkeypatch.setattr(profiles, "verify_profile", lambda account: seen.append(account.slot))
    capsys.readouterr()
    assert main(["--registry", str(registry), "validate"]) == 0
    assert seen == [1, 2]
    assert [s["verified"] for s in json.loads(capsys.readouterr().out)["slots"]] == [True, True]


def test_connect_recovers_verified_profile_after_registry_publish_failure(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    saved = onboarding.save_registry
    calls = []

    def authorize(account):
        calls.append(account.slot)
        authorize_offline(account)

    def fail_publish(*args):
        raise OSError("synthetic publish failure")

    monkeypatch.setattr(onboarding, "save_registry", fail_publish)
    with pytest.raises(OSError):
        connect(registry, authorize)
    assert not registry.exists()
    profile = tmp_path / "slot-1/authorized_user.json"
    original = profile.read_bytes()
    monkeypatch.setattr(onboarding, "save_registry", saved)
    connected = connect(registry, authorize)
    assert connected.slot == 1
    assert calls == [1], "verified unpublished credentials must not trigger another OAuth flow"
    assert profile.read_bytes() == original
    assert load_registry(registry).slot_ids() == (1,)
    assert load_registry(registry).default_account == "slot-1"


def test_remove_keeps_profile_and_connect_never_recovers_retired_slot(tmp_path, capsys):
    registry = tmp_path / "registry.json"
    first = connect(registry, authorize_offline)
    removed = connect(registry, authorize_offline)
    third = connect(registry, authorize_offline)
    removed.sessions.parent.mkdir(parents=True)
    removed.sessions.write_text('{"running": "offline-endpoint"}')
    removed.keepalive_dir.mkdir()
    keepalive = removed.keepalive_dir / "state.json"
    keepalive.write_text('{"running": {"active": true}}')
    receipt = profiles.receipt_path(removed)
    paths = (removed.adc, receipt, removed.sessions, keepalive)
    before = {path: path.read_bytes() for path in paths}
    capsys.readouterr()

    assert run(["--registry", str(registry), "remove", "--slot", "2"]) == 0
    result = capsys.readouterr()
    assert not result.err
    data = json.loads(result.out)
    assert set(data) == {"removed_slot", "removed_account_id", "default_slot", "remaining_slots",
                         "retained_paths", "warnings"}
    assert (data["removed_slot"], data["removed_account_id"], data["default_slot"]) == (2, "slot-2", 1)
    assert data["remaining_slots"] == [1, 3]
    assert set(data["retained_paths"]) == {str(p) for p in (*paths[:3], removed.home, removed.keepalive_dir)}
    assert all(label in " ".join(data["warnings"]) for label in ("Keychain", "runtimes", "keepalive", "GCP"))
    assert "example.test" not in result.out and "refresh_token" not in result.out
    assert load_registry(registry).accounts == (first, third)
    assert json.loads(registry.read_text())["retired_slots"] == [2]
    assert registry.stat().st_mode & 0o777 == 0o600
    assert {path: path.read_bytes() for path in paths} == before

    key = tmp_path / "host-key"
    key.touch(mode=0o600)
    assert main(["--registry", str(registry), "configure-ssh", "--slot", "1", "--identity", str(key)]) == 0
    authorized = []

    def authorize(account):
        authorized.append(account.slot)
        authorize_offline(account)

    fourth = connect(registry, authorize)
    assert authorized == [4]
    assert fourth.slot == 4 and fourth.account_id == "slot-4"
    assert load_registry(registry).retired_slots == (2,)
    verify_profile(removed)  # This could still be silently recovered absent durable retirement.
    assert {path: path.read_bytes() for path in paths} == before


@pytest.mark.parametrize(("removed", "replacement", "expected_default", "expected_legacy"), [
    (2, None, 4, None),
    (2, 7, 7, None),
    (4, 7, 7, "legacy"),
])
def test_remove_sets_default_and_clears_only_removed_legacy(tmp_path, capsys, removed, replacement,
                                                         expected_default, expected_legacy):
    registry = tmp_path / "registry.json"
    home = tmp_path / "legacy-home"
    oauth = tmp_path / "oauth.json"
    oauth.write_text("{}")
    oauth.chmod(0o600)
    legacy = Account("legacy", "oauth2", home, home / "sessions.json", tmp_path / "legacy/keepalive",
                     OFFLINE_CLI, oauth_config=oauth, slot=2)
    write_registry(registry, (legacy, unauthorized_slot(tmp_path, 7), unauthorized_slot(tmp_path, 4)),
                   "slot-4", "legacy")
    args = ["--registry", str(registry), "remove", "--slot", str(removed)]
    if replacement is not None:
        args += ["--default", str(replacement)]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    reloaded = load_registry(registry)
    assert result["default_slot"] == expected_default == reloaded.resolve().slot
    assert reloaded.legacy_account == expected_legacy
    assert result["remaining_slots"] == sorted({2, 7, 4} - {removed})
    if removed == 2:
        assert str(oauth) in result["retained_paths"]
        assert oauth.read_text() == "{}"


def test_remove_default_promotes_only_survivor(tmp_path, capsys):
    registry = tmp_path / "registry.json"
    one, other = unauthorized_slot(tmp_path, 1), unauthorized_slot(tmp_path, 9)
    write_registry(registry, (one, other), one.account_id, one.account_id)
    assert main(["--registry", str(registry), "remove", "--slot", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["default_slot"] == 9
    reloaded = load_registry(registry)
    assert reloaded.accounts == (other,)
    assert reloaded.default_account == other.account_id and reloaded.legacy_account is None


@pytest.mark.parametrize(("slots", "default", "args", "error"), [
    ((1,), 1, ["--slot", "1"], "last remaining slot"),
    ((1, 2), 1, ["--slot", "0"], "positive integer"),
    ((1, 2), 1, ["--slot", "-2"], "positive integer"),
    ((1, 2), 1, ["--slot", "9"], "unknown account slot"),
    ((1, 2, 3), 1, ["--slot", "1"], "requires --default"),
    ((1, 2, 3), 1, ["--slot", "1", "--default", "1"], "remaining slot"),
    ((1, 2, 3), 1, ["--slot", "1", "--default", "99"], "remaining slot"),
    ((1, 2), 1, ["--slot", "1", "--default", "0"], "remaining slot"),
    ((1, 2), 1, ["--slot", "2", "--default", "2"], "remaining slot"),
])
def test_remove_refuses_invalid_requests_without_writing(tmp_path, capsys, slots, default, args, error):
    registry = tmp_path / "registry.json"
    write_registry(registry, (unauthorized_slot(tmp_path, s) for s in slots), f"slot-{default}")
    before = registry.read_bytes()
    argv = ["--registry", str(registry), "remove", *args]
    with pytest.raises(AccountError, match=error):
        main(argv)
    assert run(argv) == 2
    result = capsys.readouterr()
    assert not result.out and result.err.startswith("colab slots: ") and error in result.err
    assert registry.read_bytes() == before


def test_remove_shares_connect_and_configure_ssh_lock(tmp_path, capsys):
    registry = tmp_path / "registry.json"
    write_registry(registry, (unauthorized_slot(tmp_path, s) for s in (1, 2)), "slot-1")
    before = registry.read_bytes()
    args = ["--registry", str(registry)]
    with try_exclusive_lock(registry.with_suffix(".lock")) as held:
        assert held
        for command in ("remove", "configure-ssh"):
            with pytest.raises(AccountError, match="in progress"):
                main([*args, command, "--slot", "2"])
        assert registry.read_bytes() == before
        assert not capsys.readouterr().out
    assert main([*args, "remove", "--slot", "2"]) == 0
    assert load_registry(registry).slot_ids() == (1,)


def test_connect_allocates_next_slot_and_keeps_default(tmp_path, capsys):
    registry = tmp_path / "registry.json"
    connect(registry, authorize_offline)
    second = connect(registry, authorize_offline)
    assert second.slot == 2 and second.account_id == "slot-2"
    data = load_registry(registry)
    assert data.slot_ids() == (1, 2) and data.default_account == "slot-1"
    assert data.resolve_slot(2).cli == OFFLINE_CLI
    out = capsys.readouterr().out
    assert "Connecting slot 2" in out and "Slot 2 connected." in out


def test_connect_cancel_does_not_publish_and_can_retry_same_slot(tmp_path):
    registry = tmp_path / "registry.json"

    def cancel(account):
        raise AccountError("synthetic cancellation")

    with pytest.raises(AccountError, match="cancellation"):
        connect(registry, cancel)
    assert not registry.exists()
    assert connect(registry, authorize_offline).slot == 1
    assert load_registry(registry).slot_ids() == (1,)


def test_connect_refuses_concurrent_connection(tmp_path):
    registry = tmp_path / "registry.json"
    calls = []
    with try_exclusive_lock(registry.with_suffix(".lock")) as held:
        assert held
        with pytest.raises(AccountError, match="in progress"):
            connect(registry, calls.append)
    assert calls == [] and not registry.exists()
    assert connect(registry, authorize_offline).slot == 1  # Control: the released lock admits connect.


@pytest.mark.parametrize("partial", ["adc", "receipt", "mismatched-pair"])
def test_connect_recovers_partial_profile_without_deleting_it(tmp_path, partial):
    registry = tmp_path / "registry.json"

    def interrupt(account):
        authorize_offline(account)
        if partial == "adc":
            account.adc.with_suffix(".identity.json").unlink()
        elif partial == "receipt":
            account.adc.unlink()
        else:
            data = json.loads(account.adc.read_text())
            data["refresh_token"] = "synthetic-interrupted-refresh"
            account.adc.write_text(json.dumps(data))
        raise OSError("synthetic interruption after partial write")

    with pytest.raises(OSError):
        connect(registry, interrupt)
    parent = tmp_path / "slot-1"
    originals = {p.name: p.read_bytes() for p in parent.glob("*.json")}
    assert not registry.exists()
    account = connect(registry, authorize_offline)
    assert account.slot == 1
    archives = list(parent.glob(".incomplete-profile-*"))
    assert len(archives) == 1
    assert {p.name: p.read_bytes() for p in archives[0].iterdir()} == originals
    assert archives[0].stat().st_mode & 0o777 == 0o700
    verify_profile(account)


def test_connect_recovers_real_import_receipt_write_failure(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    original_open = os.open
    fail_once = [True]

    def fail_receipt(path, flags, *args, **kwargs):
        if str(path).endswith("authorized_user.identity.json") and flags & os.O_CREAT and fail_once[0]:
            fail_once[0] = False
            raise OSError("synthetic receipt write failure")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_receipt)
    with pytest.raises(OSError, match="receipt write failure"):
        connect(registry, authorize_offline)
    assert not registry.exists()
    adc = tmp_path / "slot-1/authorized_user.json"
    original = adc.read_bytes()
    assert not adc.with_suffix(".identity.json").exists()
    recovered = connect(registry, authorize_offline)
    assert recovered.slot == 1
    assert next((tmp_path / "slot-1").glob(".incomplete-profile-*/authorized_user.json")).read_bytes() == original
    verify_profile(recovered)


def test_connect_rejects_symlink_profile_without_changing_target(tmp_path):
    parent = tmp_path / "slot-1"
    parent.mkdir(mode=0o700)
    target = tmp_path / "do-not-touch.json"
    target.write_text("private-test-target")
    (parent / "authorized_user.json").symlink_to(target)
    with pytest.raises(AccountError, match="non-symlink"):
        connect(tmp_path / "registry.json", authorize_offline)
    assert target.read_text() == "private-test-target"
    assert (parent / "authorized_user.json").is_symlink()


def test_authorize_remote_does_not_open_host_browser_and_prints_copyable_link(tmp_path, monkeypatch):
    import builtins
    import getpass
    import types
    import webbrowser
    import google_auth_oauthlib.flow

    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    account = Account("slot-2", "adc", home, home / "sessions.json", home / "keepalive",
                      OFFLINE_CLI, home / "authorized_user.json", slot=2)
    fake_creds = types.SimpleNamespace(refresh_token="refresh", to_json=lambda: json.dumps(
        {"type": "authorized_user", "client_id": "id", "client_secret": "secret", "refresh_token": "refresh"}))

    class FakeFlow:
        def __init__(self):
            self.redirect_uri = None
            self.credentials = fake_creds

        def authorization_url(self, **kwargs):
            assert kwargs["token_usage"] == "remote"
            return "https://accounts.google.test/authorize?state=opaque", None

        def fetch_token(self, code):
            assert code == "copied-code"

    monkeypatch.setattr(google_auth_oauthlib.flow.InstalledAppFlow, "from_client_config",
                        lambda *args, **kwargs: FakeFlow())
    opened, imported = [], []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(getpass, "getpass", lambda *args, **kwargs: "copied-code")
    monkeypatch.setattr(onboarding, "import_verified_adc", lambda *args, **kwargs: imported.append(args[0]))
    real_open = builtins.open

    class TTY:
        text = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, text):
            self.text += text

        def flush(self):
            pass

    tty = TTY()
    monkeypatch.setattr(builtins, "open",
                        lambda path, *a, **kw: tty if path == "/dev/tty" else real_open(path, *a, **kw))
    onboarding.authorize_to_profile(account)
    assert opened == []
    assert imported == [account]
    assert "https://accounts.google.test/authorize?state=opaque" in tty.text
    assert "only in this terminal" in tty.text
    assert "no retyping needed" in tty.text


def test_unconfigured_and_bad_registry_fail_closed(tmp_path, capsys):
    with pytest.raises(AccountError):
        main(["--registry", str(tmp_path / "missing"), "list"])
    bad = tmp_path / "bad"
    bad.write_text("{}")
    bad.chmod(0o600)
    with pytest.raises(AccountError):
        main(["--registry", str(bad), "validate"])
    capsys.readouterr()
    assert run(["--registry", str(bad), "validate"]) == 2
    assert capsys.readouterr().err.startswith("colab slots: ")


def test_cli_create_runtime_maps_to_upstream_without_running_it(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    home = tmp_path / "acct"
    home.mkdir(mode=0o700)
    account = Account("fixture", "oauth2", home, home / "sessions.json", home / "state", OFFLINE_CLI, slot=2)
    save_registry(registry, Registry((account,)))
    calls = []
    monkeypatch.setattr(account_cli.os, "execve", lambda executable, argv, env: calls.append((argv, env)))
    assert main(["--registry", str(registry), "create-runtime", "--slot", "2", "--session", "test",
                 "--gpu", "A100"]) == 0
    argv, env = calls[0]
    assert argv[argv.index("--") + 1:] == ["new", "-s", "test", "--gpu", "A100"]
    assert env["COLAB_ACCOUNT"] == "fixture" and env["COLAB_ACCOUNTS_FILE"] == str(registry)
    with pytest.raises(AccountError, match="GPU or TPU"):
        main(["--registry", str(registry), "create-runtime", "--slot", "2", "--gpu", "T4", "--tpu", "v5e1"])


def test_registry_configure_ssh_only_changes_path_metadata(tmp_path):
    home = tmp_path / "isolated-home"
    home.mkdir(mode=0o700)
    a = Account("slot-2", "adc", home, home / "sessions.json", home / "keepalive", OFFLINE_CLI,
                home / "adc.json", slot=2)
    registry = tmp_path / "registry.json"
    save_registry(registry, Registry((a,)))
    key = tmp_path / "key"
    key.touch(mode=0o600)
    original = json.loads(registry.read_text())
    assert main(["--registry", str(registry), "configure-ssh", "--slot", "2", "--identity", str(key)]) == 0
    after = json.loads(registry.read_text())
    assert after["accounts"][0].pop("ssh_identity") == str(key)
    original["accounts"][0].pop("ssh_identity")
    assert after == original
    assert key.read_bytes() == b""
    with pytest.raises(AccountError, match="private-key"):
        main(["--registry", str(registry), "configure-ssh", "--slot", "2", "--identity", str(key) + ".pub"])


def test_resolve_colab_cli_prefers_flag_then_env_then_path(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    on_path = bindir / "colab"
    on_path.write_text("#!/bin/sh\n")
    on_path.chmod(0o755)
    assert onboarding.resolve_colab_cli(Path("/explicit/colab"), {"COLAB_CLI": "/env/colab"}) == Path("/explicit/colab")
    assert onboarding.resolve_colab_cli(None, {"COLAB_CLI": "/env/colab"}) == Path("/env/colab")
    assert onboarding.resolve_colab_cli(None, {"PATH": str(bindir)}) == on_path
    with pytest.raises(AccountError, match="not found"):
        onboarding.resolve_colab_cli(None, {"PATH": str(tmp_path / "empty")})
    with pytest.raises(AccountError, match="absolute"):
        onboarding.resolve_colab_cli(Path("relative/colab"), {})


def _adapter(args, registry, **extra):
    return subprocess.run([sys.executable, "-B", "-P", "-m", "mpcolab.account_exec", *args],
                          env=child_env(COLAB_ACCOUNTS_FILE=str(registry), HOME=str(registry.parent / "host-home"),
                                        **extra),
                          capture_output=True, text=True, timeout=60)


def test_direct_account_cli_injects_identity_before_official_cli(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    identity = tmp_path / "key"
    identity.touch(mode=0o600)
    fixture = tmp_path / "fake_cli.py"
    fixture.write_text('import json, os, sys\nprint(json.dumps({"argv": sys.argv[1:], "home": os.environ["HOME"]}))\n')
    a = Account("slot-2", "oauth2", home, home / "sessions.json", home / "keepalive", fixture,
                slot=2, ssh_identity=identity)
    path = tmp_path / "registry.json"
    save_registry(path, Registry((a,)))
    result = _adapter(["--account", "slot-2", "--", "ssh", "-s", "existing", "--", "true"], path)
    assert result.returncode == 0, "adapter did not reach offline fixture"
    output = json.loads(result.stdout)
    assert output["argv"][-4:] == ["--identity", str(identity), "--", "true"]
    assert output["argv"][output["argv"].index("--config") + 1] == str(a.sessions)
    assert output["home"] == str(home)


def test_adapter_refuses_sign_in_and_bad_bridge_prefix(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    marker = tmp_path / "ran"
    fixture = tmp_path / "fake_cli.py"
    fixture.write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
    a = Account("one", "oauth2", home, home / "sessions.json", home / "keepalive", fixture, slot=1)
    path = tmp_path / "registry.json"
    save_registry(path, Registry((a,)))
    refused = _adapter(["--account", "one", "--", "login"], path)
    assert refused.returncode == 2
    assert refused.stderr.startswith("colab account: authentication/update requires")
    bridge = _adapter(["--mcp-bridge", "--auth", "adc", "sessions"], path, COLAB_ACCOUNT="one",
                      COLAB_MCP_AUTH="oauth2")
    assert bridge.returncode == 2 and "invalid MCP backend auth prefix" in bridge.stderr
    assert not marker.exists()
    accepted = _adapter(["--mcp-bridge", "--auth", "oauth2", "sessions"], path, COLAB_ACCOUNT="one",
                        COLAB_MCP_AUTH="oauth2")
    assert accepted.returncode == 0, accepted.stderr
    assert marker.read_text() == "ran"  # Control: the matching prefix reaches the CLI.
