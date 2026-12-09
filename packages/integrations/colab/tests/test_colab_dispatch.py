"""Dispatcher and worker actor tests with fake workers and a real offline stdio MCP fixture."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from mcp import types
from mcp.client.stdio import StdioServerParameters

from colab_testkit import FAKE_MCP_WORKER, acct
from mpcolab import dispatch
from mpcolab.dispatch import BACKEND_SHIM, Dispatcher, Worker, parse_session_names, worker_parameters
from mpcolab.slots import Account, AccountError, Registry


def tool(name="colab_exec"):
    return types.Tool(name=name, description="original",
                      inputSchema={"type": "object", "properties": {"session": {"type": "string"}}})


class FakeWorker:
    def __init__(self, account, *, fail=False, strict_meta=False):
        self.account = account
        self.generation = 1
        self.calls = []
        self.fail = fail
        self.strict_meta = strict_meta
        self.pending = set()
        self.sessions = {"same"}

    async def request(self, method, name, args, **kwargs):
        self.calls.append((name, args, kwargs))
        await asyncio.sleep(0.001)
        if self.fail:
            raise AccountError("sensitive simulated exception")
        meta = kwargs.get("meta") or {}
        if self.strict_meta and any(str(k).startswith("io.modelcontextprotocol/") for k in meta):
            raise RuntimeError("worker session rejects foreign wire envelope")
        if name == "colab_sessions":
            text = "\n".join(f"[{s}] ep-{self.account.account_id} | Hardware: T4 | Shape: Standard | Variant: GPU"
                             for s in self.sessions)
            return types.CallToolResult(content=[types.TextContent(
                text=text or "[colab] No active sessions found on server.")])
        if name == "colab_stop":
            self.sessions.discard(args["session"])
        if name == "colab_drive_mount_start":
            self.pending.add(args["session"])
        if name == "colab_drive_mount_finish":
            assert args["session"] in self.pending
            self.pending.remove(args["session"])
        if name == "input":
            if kwargs.get("request_state") == "upstream":
                return types.CallToolResult(content=[types.TextContent(text="resumed")])
            return types.InputRequiredResult(inputRequests={}, requestState="upstream")
        return types.CallToolResult(content=[types.TextContent(text=self.account.account_id),
                                             types.ImageContent(type="image", data="YWJj", mimeType="image/png")],
                                    structuredContent={"account": self.account.account_id}, _meta={"original": True})

    async def close(self):
        pass


def make_dispatcher(tmp_path, names=("colab_exec",), default=None, **worker_kw):
    accounts = (acct(tmp_path, "one"), acct(tmp_path, "two"), acct(tmp_path, "third"))
    workers = {a.account_id: FakeWorker(a, **worker_kw) for a in accounts}
    local_calls = []

    async def local(name, args):
        local_calls.append((name, args))
        return types.CallToolResult(content=[types.TextContent(text="local")])

    d = Dispatcher(Registry(accounts, default), [tool(n) for n in names], local_call=local,
                   worker_factory=lambda a: workers[a.account_id])
    return d, workers, local_calls


def test_slot_routes_to_exact_worker_and_rejects_old_account_selection(tmp_path):
    async def run():
        d, workers, local_calls = make_dispatcher(tmp_path, ("colab_exec", "colab_notebook_read"))
        result = await d.call("colab_exec", {"slot": 2, "session": "same"})
        assert result.structured_content == {"account": "two"}
        assert workers["two"].calls[-1][1] == {"session": "same"}  # slot is consumed, never forwarded
        assert not workers["one"].calls and not workers["third"].calls
        before = len(workers["two"].calls)
        for args in ({"account": "two", "session": "same"}, {"slot": 1, "account": "two", "session": "same"},
                     {"slot": 2, "account": "two", "session": "same"}):
            rejected = await d.call("colab_exec", args)
            assert rejected.is_error and "use slot" in rejected.content[0].text
        assert (await d.call("colab_notebook_read", {"account": "two"})).is_error
        assert (await d.call("read_notebook", {"slot": 1})).is_error
        assert not (await d.call("read_notebook", {"path": "x.ipynb"})).is_error
        assert local_calls == [("colab_notebook_read", {"path": "x.ipynb"})]
        assert not workers["one"].calls and not workers["third"].calls
        assert len(workers["two"].calls) == before
        unknown = await d.call("execute_code", {"slot": 9, "session": "same"})
        assert unknown.is_error and "unknown account slot" in unknown.content[0].text
    asyncio.run(run())


def test_old_and_new_names_use_same_worker_state(tmp_path):
    account = Account("fixture", "oauth2", tmp_path, tmp_path / "sessions.json", tmp_path / "state",
                      tmp_path / "offline-cli")
    calls = []

    class Recorder:
        generation = 1

        async def request(self, method, name, args, **kw):
            calls.append((name, args))
            return types.CallToolResult(content=[types.TextContent(text="ok")])

        async def close(self):
            pass

    async def local(name, args):
        return types.CallToolResult(content=[])

    catalog = [types.Tool(name="colab_new", inputSchema={"type": "object", "properties": {}})]
    d = Dispatcher(Registry((account,)), catalog, local_call=local, worker_factory=lambda _: Recorder())

    async def run():
        assert not (await d.call("create_runtime", {"slot": 1})).is_error
        assert not (await d.call("colab_new", {"slot": 1})).is_error
    asyncio.run(run())
    assert calls == [("colab_new", {}), ("colab_new", {})]


def test_schemas_extend_only_remote_and_keep_original_metadata(tmp_path):
    d, workers, _ = make_dispatcher(tmp_path, ("colab_exec", "colab_notebook_read", "colab_usage"))
    tools = {t.name: t for t in d.tools()}
    assert set(tools) == {"execute_code", "read_notebook", "get_balance", "list_slots"}
    assert tools["execute_code"].input_schema["properties"]["slot"]["anyOf"][0] == {"type": "integer", "minimum": 1}
    assert "account" not in tools["execute_code"].input_schema["properties"]
    assert "slot" not in tools["read_notebook"].input_schema["properties"]
    assert tools["execute_code"].input_schema["properties"]["session"] == {"type": "string"}
    assert tools["execute_code"].description.endswith("session/job state never crosses slots.")
    assert tools["get_balance"].description.endswith("returns per-slot results and partial_errors.")
    assert tools["get_balance"].output_schema is None
    assert "slot" not in d.catalog["colab_exec"].input_schema["properties"]  # Upstream catalog stays untouched.
    assert set(workers) == {"one", "two", "third"}
    assert not any(name.startswith("colab_") for name in tools)
    colliding = Dispatcher(Registry((acct(tmp_path, "solo"),)), [types.Tool(
        name="colab_exec", inputSchema={"type": "object", "properties": {"slot": {"type": "string"}}})],
        local_call=None, worker_factory=lambda a: None)
    with pytest.raises(AccountError, match="collides"):
        colliding.tools()


def test_account_routing_result_fidelity_and_no_failure_rotation(tmp_path):
    async def run():
        d, workers, _ = make_dispatcher(tmp_path)
        result = await d.call("colab_exec", {"slot": 2, "session": "same"})
        assert result.structured_content == {"account": "two"}
        assert result.content[1].data == "YWJj"
        assert result.meta == {"original": True}
        assert not workers["one"].calls and not workers["third"].calls
        workers["two"].fail = True
        failed = await d.call("colab_exec", {"slot": 2, "session": "same"})
        assert failed.is_error
        assert "sensitive" not in failed.content[0].text
        assert not workers["one"].calls and not workers["third"].calls
        ambiguous = await d.call("colab_exec", {"session": "same"})
        assert ambiguous.is_error and "multiple accounts" in ambiguous.content[0].text
        local = await d.call("list_slots")
        assert [r["slot"] for r in local.structured_content["slots"]] == [1, 2, 3]
        assert local.structured_content["default_slot"] is None
        assert (await d.call("colab_accounts", {"slot": 1})).is_error
    asyncio.run(run())


def test_default_slot_is_used_only_when_declared(tmp_path):
    async def run():
        d, workers, _ = make_dispatcher(tmp_path, default="third")
        result = await d.call("execute_code", {"session": "same"})
        assert result.structured_content == {"account": "third"}
        assert (await d.call("list_slots")).structured_content["default_slot"] == 3
    asyncio.run(run())


def test_aggregate_partial_errors_not_zero_and_named_result_unchanged(tmp_path):
    async def run():
        d, workers, _ = make_dispatcher(tmp_path, ("colab_usage", "colab_sessions"))
        workers["two"].fail = True
        data = (await d.call("get_balance")).structured_content
        assert [r["slot"] for r in data["slots"]] == [1, 3]
        assert data["partial_errors"] == [{"slot": 2, "error": "account query failed"}]
        assert data["complete"] is False
        direct = await d.call("colab_usage", {"slot": 1})
        assert direct.structured_content == {"account": "one"}
        for w in workers.values():
            w.fail = True
        everything_failed = await d.call("colab_usage")
        assert everything_failed.is_error and everything_failed.structured_content["slots"] == []
    asyncio.run(run())


def test_mount_pending_isolated_and_stop_verified_in_same_account(tmp_path):
    async def run():
        d, workers, _ = make_dispatcher(
            tmp_path, ("colab_drive_mount_start", "colab_drive_mount_finish", "colab_stop", "colab_sessions"))
        for slot in (1, 2):
            await d.call("colab_drive_mount_start", {"slot": slot, "session": "same"})
        await d.call("colab_drive_mount_finish", {"slot": 1, "session": "same"})
        assert workers["two"].pending == {"same"}
        stopped = await d.call("stop_runtime", {"slot": 1, "session": "same"})
        assert not stopped.is_error
        assert workers["one"].sessions == set() and workers["two"].sessions == {"same"}
        missing = await d.call("colab_stop", {"slot": 1, "session": "same"})
        assert missing.is_error and "not active" in missing.content[0].text
        implicit = await d.call("colab_stop", {"slot": 2})
        assert not implicit.is_error and workers["two"].sessions == set()
    asyncio.run(run())


def test_input_required_bound_to_account_and_worker_generation(tmp_path):
    async def run():
        d, workers, _ = make_dispatcher(tmp_path, ("input",))
        first = await d.call("input", {"slot": 1})
        assert isinstance(first, types.InputRequiredResult)
        assert first.request_state != "upstream"  # Upstream state never leaks to the client.
        bad = await d.call("input", {"slot": 2}, request_state=first.request_state)
        assert bad.is_error
        good = await d.call("input", {}, request_state=first.request_state, input_responses={})
        assert good.content[0].text == "resumed"
        replay = await d.call("input", {}, request_state=first.request_state)
        assert replay.is_error and "expired" in replay.content[0].text
        first = await d.call("input", {"slot": 1})
        workers["one"].generation += 1
        bad = await d.call("input", {}, request_state=first.request_state)
        assert bad.is_error and "restarted" in bad.content[0].text
    asyncio.run(run())


def test_session_parser_does_not_treat_errors_as_no_sessions():
    with pytest.raises(AccountError):
        parse_session_names(types.CallToolResult(content=[types.TextContent(text="ERROR: unauthorized")]))
    with pytest.raises(AccountError):
        parse_session_names(types.CallToolResult(content=[types.TextContent(text="x")], isError=True))
    assert parse_session_names(types.CallToolResult(content=[types.TextContent(
        text="[colab] No active sessions found on server.")])) == []
    assert parse_session_names(types.CallToolResult(content=[types.TextContent(
        text="[a] ep | Hardware: T4 | Shape: Standard | Variant: GPU\n[b] ep2 | Hardware: L4 | Shape: High | Variant: GPU")
    ])) == ["a", "b"]


CLAUDE_CODE_ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "claude-code", "version": "2.1.325"},
    "io.modelcontextprotocol/clientCapabilities": {},
    "progressToken": "p1",
}


def test_explicit_slot_does_not_forward_request_envelope_to_worker(tmp_path, monkeypatch):
    async def run():
        d, workers, _ = make_dispatcher(tmp_path, strict_meta=True)
        result = await d.call("colab_exec", {"slot": 2, "session": "same"}, meta=CLAUDE_CODE_ENVELOPE)
        assert not result.is_error, result.content[0].text
        assert workers["two"].calls[-1][2].get("meta") == {"progressToken": "p1"}
        only_envelope = {k: v for k, v in CLAUDE_CODE_ENVELOPE.items() if k.startswith("io.modelcontextprotocol/")}
        assert not (await d.call("colab_exec", {"slot": 2, "session": "same"}, meta=only_envelope)).is_error
        assert workers["two"].calls[-1][2].get("meta") is None
        # Negative control: forwarding the envelope unchanged makes the strict worker fail.
        monkeypatch.setattr(dispatch, "_forward_meta", lambda meta: meta)
        broken = await d.call("colab_exec", {"slot": 2, "session": "same"}, meta=CLAUDE_CODE_ENVELOPE)
        assert broken.is_error and broken.content[0].text == "account worker request failed"
    asyncio.run(run())


def test_worker_parameters_isolate_account_and_use_backend_shim(tmp_path):
    a = acct(tmp_path, "one")
    inherited = {"HOME": "/host", "PATH": os.environ["PATH"], "GOOGLE_CLOUD_PROJECT": "wrong",
                 "COLAB_ACCOUNTS_FILE": str(tmp_path / "registry.json"), "COLAB_MCP_WORKDIR": str(tmp_path)}
    params = worker_parameters(a, inherited)
    assert params.command == sys.executable
    assert params.args == ["-B", "-P", "-m", "mpcolab.worker"]
    assert params.cwd == str(tmp_path.resolve())
    env = params.env
    assert env["HOME"] == str(a.home) and env["COLAB_ACCOUNT"] == "one"
    assert env["COLAB_BIN"] == str(BACKEND_SHIM) and os.access(BACKEND_SHIM, os.X_OK)
    assert "-P -m mpcolab.account_exec --mcp-bridge" in BACKEND_SHIM.read_text()
    assert env["COLAB_ACCOUNT_PYTHON"] == sys.executable
    assert env["COLAB_MCP_DRIVE"] == "0" and env["COLAB_MCP_DRIVE_DIR"] == str(a.home / ".config/colab-mcp/drive")
    assert env["PYTHON_KEYRING_BACKEND"] == "keyring.backends.fail.Keyring"
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == str(a.adc) and "GOOGLE_CLOUD_PROJECT" not in env
    keychain = worker_parameters(acct(tmp_path, "kc", "oauth2"), inherited).env
    assert "PYTHON_KEYRING_BACKEND" not in keychain and "GOOGLE_APPLICATION_CREDENTIALS" not in keychain


def test_actual_mcp_worker_serialization_concurrency_and_crash_isolation(tmp_path):
    def params(alias):
        return StdioServerParameters(command=sys.executable, args=["-B", str(FAKE_MCP_WORKER)],
                                     env={"HOME": str(tmp_path / alias), "COLAB_ACCOUNT": alias,
                                          "GOOGLE_APPLICATION_CREDENTIALS": str(tmp_path / alias / "adc.json"),
                                          "PYTHONDONTWRITEBYTECODE": "1"})

    async def run():
        one, two = Worker(params("one")), Worker(params("two"))
        try:
            results = await asyncio.wait_for(asyncio.gather(
                one.request("call_tool", "echo", {}), one.request("call_tool", "echo", {}),
                two.request("call_tool", "echo", {})), 15)
            assert [x.structured_content["account"] for x in results] == ["one", "one", "two"]
            assert [x.structured_content["sequence"] for x in results] == [1, 2, 1]
            assert all(x.structured_content["active"] == 1 for x in results)
            assert results[0].content[1].data == "YWJj"
            with pytest.raises(AccountError):
                await asyncio.wait_for(one.request("call_tool", "crash", {}), 10)
            still = await two.request("call_tool", "echo", {})
            assert still.structured_content["sequence"] == 2
            await asyncio.sleep(0)
            restarted = await one.request("call_tool", "echo", {})
            assert restarted.structured_content["sequence"] == 1
            assert one.generation == 2 and two.generation == 1
        finally:
            await one.close()
            await two.close()
    asyncio.run(run())
