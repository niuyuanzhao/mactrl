"""Isolated Antigravity CLI sampling and feature-record cache tests."""

from copy import deepcopy
import gzip
from http.client import HTTPConnection
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from mpgateway.features import agy, agy_runtime as runtime
from test_agy_features_sync import _synthetic_agy_binary


def _request(home="$SANDBOX_HOME", cid="$SESSION_ID"):
    def tool(name, required, **fields):
        props = {k: {"type": v} if isinstance(v, str) else v for k, v in fields.items()}
        return {"name": name, "description": name, "parameters": {
            "type": "OBJECT", "properties": props, "required": required.split()}}

    pair = tool("pair", "Target Replacement", Target="STRING", Replacement="STRING")["parameters"]
    declarations = [
        tool("read_file", "Path", Path="STRING", StartLine="INTEGER", EndLine="INTEGER", ByteOffset="INTEGER"),
        tool("write_file", "Path Content", Path="STRING", Content="STRING", Append="BOOLEAN", Overwrite="BOOLEAN"),
        tool("edit_file", "Path", Path="STRING", Target="STRING", Replacement="STRING",
             Edits={"type": "ARRAY", "items": pair}),
        tool("run_command", "CommandLine toolSummary WaitMsBeforeAsync", CommandLine="STRING", toolSummary="STRING",
             WaitMsBeforeAsync="INTEGER", IsDaemon="BOOLEAN", NotificationTimeoutSeconds="INTEGER"),
        tool("search_web", "query", query="STRING"),
    ]
    stable = "".join(f"<{s}>\nExample\n</{s}>\n" for s in
                     ("identity", "guidelines", "communication_style", "cli_overrides"))
    system = stable + f"<user_information>\nWorkspace: {home}/work\nConversation ID: {cid}\n</user_information>"
    return {"systemInstruction": {"parts": [{"text": system}]},
            "tools": [{"functionDeclarations": declarations}], "contents": []}


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "antigravity-cli"
    cli = root / "1.2.3,456" / "antigravity"
    cli.parent.mkdir(parents=True)
    cli.write_bytes(_synthetic_agy_binary())
    cli.chmod(0o700)
    monkeypatch.setattr(runtime, "DEFAULT_CLI_CASKROOM", root)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(runtime, "_TMP_ROOT", str(tmp_path))
    monkeypatch.setattr(runtime, "run_argv", lambda *a, **kw: pytest.fail("unexpected executable"))
    return tmp_path / "features.json", dict(desktop_path=cli, cli_path=cli, cpa_path=tmp_path / "missing")


def test_sync_cache_repair_and_retry(installation, monkeypatch):
    target, options = installation
    calls = []

    def sample(binary, digest):
        calls.append(digest)
        assert binary == options["cli_path"]
        if len(calls) in (3, 4):
            raise OSError("private process output")
        return {"gemini": _request(), "claude": _request()}

    monkeypatch.setattr(runtime, "_sample", sample)
    assert agy.sync(target, check=True, **options).status == "changed"
    assert not target.exists() and not calls
    assert agy.sync(target, **options).changed
    doc = agy.load_definitions(target)
    block = doc["extracted"]
    assert block["cli_runtime"] == {"sha256": block["cli"]["sha256"], "version": "1.2.3,456",
                                    "profiles": {"gemini": _request(), "claude": _request()}}
    before = target.stat()
    assert agy.sync(target, **options).status == "ok"
    assert target.stat().st_mtime_ns == before.st_mtime_ns and len(calls) == 1

    del block["cli_runtime"]["profiles"]["claude"]
    target.write_text(json.dumps(doc))
    assert agy.sync(target, **options).changed and len(calls) == 2
    cli = options["cli_path"]
    cli.write_bytes(cli.read_bytes() + b"\0updated")
    for changed in (True, False):
        result = agy.sync(target, **options)
        assert result.ok and result.changed is changed and "last-good" in result.message
        assert "private process output" not in str(result)
        saved = agy.load_definitions(target)["extracted"]
        assert saved["cli_runtime"]["sha256"] == calls[0]
        assert saved["cli_runtime_drift"] == {"sampling": "CLI sampling failed (OSError)"}
    assert agy.sync(target, **options).changed
    assert target.stat().st_ino == before.st_ino
    assert len(calls) == 5 and calls[0] == calls[1] != calls[2] == calls[3] == calls[4]
    saved = agy.load_definitions(target)["extracted"]
    assert saved["cli_runtime"]["sha256"] == calls[-1] and "sampling" not in saved.get("cli_runtime_drift", {})


def test_excludes_custom_roots_symlinks_and_other_hosts(installation, monkeypatch):
    target, options = installation
    cli = options["cli_path"]
    assert agy.sync(target, cli_caskroom=cli.parent.parent, **options).ok
    alternate = cli.parent / "other"
    cli.rename(alternate)
    cli.symlink_to(alternate)
    assert agy.sync(target, **options).details["cli_runtime_warning"]
    assert agy.sync(target, **{**options, "cli_path": alternate}).ok
    cli.unlink()
    alternate.rename(cli)
    monkeypatch.setattr(runtime.sys, "platform", "linux")
    assert agy.sync(target, **options).ok
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


def test_refuses_bad_digest_signature_and_unstable_pair(installation, monkeypatch):
    target, options = installation
    with pytest.raises(runtime._SampleError, match="changed"):
        runtime._sample(options["cli_path"], "0" * 64)

    def verify(argv, **kwargs):
        assert argv[0] == "/usr/bin/sandbox-exec" and "(deny network*)" in argv[2]
        assert argv[3] == "/usr/bin/codesign" and runtime._SIGNER in argv[-2]
        assert Path(argv[-1]) != options["cli_path"]
        assert kwargs["timeout"] <= 5
        return SimpleNamespace(returncode=1 if not target.exists() else 0)

    monkeypatch.setattr(runtime, "run_argv", verify)
    assert "signature" in agy.sync(target, **options).message
    samples = iter([_request(), _request(), _request(), _request("different")])
    monkeypatch.setattr(runtime, "_capture", lambda *args: next(samples))
    assert "inconsistent" in agy.sync(target, **options).message
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


@pytest.mark.parametrize("case", ["success", "unauthorized", "duplicate", "timeout", "unacknowledged", "incomplete"])
def test_loopback_handshake_and_cleanup(case, installation, monkeypatch):
    homes = []
    incomplete = HTTPConnection("127.0.0.1", timeout=2)
    monkeypatch.setenv("AGY_LLM_GATEWAY_API_KEY", "must-not-inherit")
    monkeypatch.setenv("HTTPS_PROXY", "must-not-inherit")

    def send(argv, *, env, cwd, timeout, max_output_bytes):
        home = Path(env["HOME"])
        homes.append(home)
        assert env["TMPDIR"] == str(home) and cwd == home / "work"
        assert "must-not-inherit" not in env.values() and env["SHELL"] == "/bin/zsh"
        assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
        assert argv[0] == "/usr/bin/sandbox-exec" and timeout <= 12 and max_output_bytes <= 65536
        url = urlsplit(env["AGY_LLM_GATEWAY_URL"])
        assert url.hostname == "127.0.0.1" and url.port
        assert "(deny default)" in argv[2] and "(deny network*)" in argv[2]
        assert f'(remote ip "localhost:{url.port}")' in argv[2]
        if case == "incomplete":
            incomplete.port = url.port
            incomplete.send(b"POST / HTTP/1.1\r\nContent-Length:")
            return SimpleNamespace(timed_out=True)
        raw = _request(str(home), str(uuid4()))
        raw["contents"] = [{"role": "user", "parts": [{"text": argv[-1]}]}]
        raw["systemInstruction"]["role"] = "system"
        raw["session"] = "discard"
        token = env["AGY_LLM_GATEWAY_API_KEY"] if case != "unauthorized" else "wrong"
        assert token not in argv
        for n in range(2 if case == "duplicate" else 1):
            client = HTTPConnection(url.hostname, url.port, timeout=2)
            try:
                client.request("POST", "/v1beta/models/test:streamGenerateContent",
                               gzip.compress(json.dumps(raw).encode()), {"Authorization": f"Bearer {token}"})
                response = client.getresponse()
                assert response.status == (403 if case == "unauthorized" else 400)
                if not n:
                    ack = response.read()
            finally:
                client.close()
        return SimpleNamespace(timed_out=case == "timeout", stderr=b"" if case == "unacknowledged" else ack,
                               stdout=b"")

    monkeypatch.setattr(runtime, "run_argv", send)
    args = (installation[1]["cli_path"], "test", "synthetic prompt", monotonic() + 20)
    if case == "success":
        assert runtime._capture(*args) == _request()
    else:
        try:
            with pytest.raises(runtime._SampleError):
                runtime._capture(*args)
        finally:
            incomplete.close()
    assert homes and not homes[0].exists()


def test_rejects_leaks_extra_turns_and_expansion(monkeypatch):
    home, cid = "/private/tmp/synthetic", str(uuid4())
    body = _request(home, cid)
    body["contents"] = [{"role": "user", "parts": [{"text": "synthetic prompt"}]}]
    for value in ("synthetic key", "synthetic prompt", cid, home, str(Path("/Users") / "example"), "127.0.0.1:1234"):
        body["tools"][0]["functionDeclarations"][0]["description"] = value
        with pytest.raises(ValueError):
            runtime._normalize(json.dumps(body).encode(), home, "synthetic key", "synthetic prompt")
    body["tools"] = _request()["tools"]
    with pytest.raises(ValueError, match="synthetic turn"):
        runtime._normalize(json.dumps(body).encode(), home, "key", "unrelated turn")
    body["contents"].append({"role": "model"})
    with pytest.raises(ValueError):
        runtime._normalize(json.dumps(body).encode(), home, "key", "prompt")
    monkeypatch.setattr(runtime, "_LIMIT", 128)
    with pytest.raises(ValueError, match="oversized"):
        runtime._normalize(gzip.compress(b" " * 129), home, "key", "prompt")


def test_rejects_cached_conversation_history(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_sample", lambda *args: {"gemini": _request(), "claude": _request()})
    assert agy.sync(target, **options).ok
    doc = agy.load_definitions(target)
    doc["extracted"]["cli_runtime"]["profiles"]["gemini"]["contents"] = [{"role": "user"}]
    target.write_text(json.dumps(doc))
    assert agy.sync(target, check=True, **options).status == "changed"
    assert agy.load_definitions(target) == doc
    assert agy.sync(target, **options).changed
    assert agy.load_definitions(target)["extracted"]["cli_runtime"]["profiles"]["gemini"] == _request()


def test_rejects_install_replaced_mid_sample(installation, monkeypatch):
    target, options = installation

    def replace_cli(binary, digest):
        replacement = binary.with_suffix(".new")
        replacement.write_bytes(binary.read_bytes() + b"updated")
        replacement.chmod(0o700)
        replacement.replace(binary)
        return {"gemini": _request(), "claude": _request()}

    monkeypatch.setattr(runtime, "_sample", replace_cli)
    result = agy.sync(target, **options)
    assert result.ok and "changed during sampling" in result.message
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


@pytest.mark.parametrize("family", ["gemini", "claude"])
def test_core_rejection_keeps_pair_reports_diff_and_recovers(installation, monkeypatch, family):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    monkeypatch.setattr(runtime, "_sample", lambda *args: profiles)
    assert agy.sync(target, **options).ok
    previous = agy.load_definitions(target)["extracted"]["cli_runtime"]
    cli = options["cli_path"]
    cli.write_bytes(cli.read_bytes() + b"\0changed")
    check = agy.sync(target, check=True, **options)
    assert "pending" in check.message and "last-good" in check.message
    assert agy.load_definitions(target)["extracted"]["cli_runtime"] == previous
    schema = profiles[family]["tools"][0]["functionDeclarations"][0]["parameters"]
    schema["required"].append("ExtraField")
    schema["properties"]["ExtraField"] = {"type": "STRING"}
    for changed in (True, False):
        stamp = target.stat().st_mtime_ns
        result = agy.sync(target, **options)
        saved = agy.load_definitions(target)["extracted"]
        assert result.changed is changed and result.ok
        assert "last-good" in result.message and "ExtraField" in result.message
        assert saved["cli_runtime"] == previous and saved["cli"]["sha256"] != previous["sha256"]
        assert "ExtraField" in saved["cli_runtime_drift"][family + ".read_file"]
        assert result.details["cli_runtime_drift"] == saved["cli_runtime_drift"]
        if not changed:
            assert target.stat().st_mtime_ns == stamp
    profiles[family] = _request()
    assert agy.sync(target, **options).changed
    saved = agy.load_definitions(target)["extracted"]
    assert saved["cli_runtime"]["sha256"] == saved["cli"]["sha256"]
    assert family + ".read_file" not in saved.get("cli_runtime_drift", {})


def test_non_core_drift_promoted_and_reported_on_cache_hit(installation, monkeypatch):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    profiles["claude"]["tools"][0]["functionDeclarations"][-1]["parameters"]["required"].append("ExtraField")
    monkeypatch.setattr(runtime, "_sample", lambda *args: profiles)
    assert agy.sync(target, **options).changed
    monkeypatch.setattr(runtime, "_sample", lambda *args: pytest.fail("repeated successful capture"))
    result = agy.sync(target, **options)
    saved = agy.load_definitions(target)["extracted"]
    assert result.ok and not result.changed and "per-tool" in result.message
    assert saved["cli_runtime"]["profiles"] == profiles
    assert "ExtraField" in saved["cli_runtime_drift"]["claude.search_web"]
    assert "gemini.search_web" not in saved["cli_runtime_drift"]


def test_bad_core_with_no_valid_predecessor_never_published(installation, monkeypatch):
    target, options = installation
    profiles = {"gemini": _request(), "claude": _request()}
    profiles["gemini"]["tools"][0]["functionDeclarations"].pop(0)
    monkeypatch.setattr(runtime, "_sample", lambda *args: profiles)
    result = agy.sync(target, **options)
    assert "static fallback" in result.message and "gemini.read_file" in result.message
    saved = agy.load_definitions(target)
    assert "cli_runtime" not in saved["extracted"]
    invalid = {"version": "1.0", "sha256": "a" * 64, "profiles": deepcopy(profiles)}
    saved["extracted"]["cli_runtime"] = invalid
    target.write_text(json.dumps(saved))
    assert agy.sync(target, **options).changed
    assert "cli_runtime" not in agy.load_definitions(target)["extracted"]


def test_missing_cli_keeps_verified_runtime(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_sample", lambda *args: {"gemini": _request(), "claude": _request()})
    assert agy.sync(target, **options).ok
    previous = agy.load_definitions(target)["extracted"]["cli_runtime"]
    options["cli_path"] = target.parent / "absent"
    result = agy.sync(target, **options)
    assert "last-good" in result.message and "unavailable" in result.message
    assert agy.load_definitions(target)["extracted"]["cli_runtime"] == previous


@pytest.mark.parametrize("field", ["sha256", "version", "template", "profiles"])
def test_invalid_evidence_is_not_saved_or_reused(field):
    good = {"sha256": "a" * 64, "version": "1.2.3", "profiles": {"gemini": _request(), "claude": _request()}}
    bad = deepcopy(good)
    if field == "template":
        part = bad["profiles"]["claude"]["systemInstruction"]["parts"][0]
        part["text"] = part["text"].replace("identity", "unknown")
    else:
        bad[field] = "invalid"
    selected, drift = runtime.select_cli_runtime(good, bad)
    assert selected is good and "sampling" in drift
    assert runtime.select_cli_runtime(bad, bad)[0] is None


def test_matching_digest_across_version_renames(installation, monkeypatch):
    target, options = installation
    monkeypatch.setattr(runtime, "_sample", lambda *args: {"gemini": _request(), "claude": _request()})
    assert agy.sync(target, **options).ok
    previous = agy.load_definitions(target)["extracted"]["cli_runtime"]
    monkeypatch.setattr(runtime, "_sample", lambda *args: pytest.fail("unnecessary CLI launch"))
    cli = options["cli_path"]
    renamed = cli.parent.with_name("1.2.4")
    cli.parent.rename(renamed)
    options.update(cli_path=renamed / cli.name, desktop_path=renamed / cli.name)
    assert agy.sync(target, **options).changed
    assert agy.load_definitions(target)["extracted"]["cli_runtime"] == {**previous, "version": "1.2.4"}
