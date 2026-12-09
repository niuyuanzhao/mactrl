"""End-to-end stdio tests of `python -m mpcolab.mcp_server`.

The launcher runs the real installed upstream colab_cli_mcp catalog; each slot's
worker runs the real upstream server whose COLAB_BIN reaches an offline Python
CLI fixture through the account adapter. No authentication or cloud calls.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from colab_testkit import acct, authorize_offline, child_env, registry_file
from mpcolab.mcp_server import PERMISSION_RULE, SERVER_NAME


def _accounts(tmp_path, *aliases):
    accounts = tuple(acct(tmp_path, alias) for alias in aliases)
    for account in accounts:
        authorize_offline(account)
    return accounts


def _launcher(tmp_path, registry):
    home = tmp_path / "host-home"
    home.mkdir(exist_ok=True)
    return StdioServerParameters(command=sys.executable, args=["-B", "-P", "-m", "mpcolab.mcp_server"],
                                 env=child_env(COLAB_ACCOUNTS_FILE=str(registry), HOME=str(home),
                                               COLAB_MCP_WORKDIR=str(tmp_path)),
                                 cwd=str(tmp_path))


async def _session(tmp_path, registry, body, *, discover=False):
    with open(os.devnull, "w") as quiet:
        async with stdio_client(_launcher(tmp_path, registry), errlog=quiet) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await (client.discover() if discover else client.initialize())
                return await asyncio.wait_for(body(client), 60)


def _text(result):
    return "".join(getattr(c, "text", "") for c in result.content)


def test_launcher_lists_43_public_tools_and_routes_each_slot(tmp_path):
    a, b = _accounts(tmp_path, "one", "two")
    registry = registry_file(tmp_path, (a, b))

    async def body(client):
        tools = (await client.list_tools()).tools
        by_name = {t.name: t for t in tools}
        assert len(tools) == 43
        assert {"run_script", "list_slots", "execute_code", "get_balance", "list_runtimes"} <= set(by_name)
        assert not any(name.startswith("colab_") for name in by_name)
        assert "slot" in by_name["execute_code"].input_schema["properties"]
        assert "slot" not in by_name["read_notebook"].input_schema["properties"]
        assert "account" not in by_name["read_notebook"].input_schema["properties"]
        balances = await asyncio.gather(client.call_tool("get_balance", {"slot": 1}),
                                        client.call_tool("colab_usage", {"slot": 2}))
        assert "account=one" in _text(balances[0]) and "account=two" in _text(balances[1])
        assert not balances[0].is_error and not balances[1].is_error
        aggregate = await client.call_tool("list_runtimes", {})
        rows = aggregate.structured_content["slots"]
        assert [r["slot"] for r in rows] == [1, 2]
        assert aggregate.structured_content["partial_errors"] == []
        assert "endpoint-two" in json.dumps(rows[1])
        ambiguous = await client.call_tool("execute_code", {"session": "same", "code": "1"})
        assert ambiguous.is_error and "multiple accounts" in _text(ambiguous)
        local_with_slot = await client.call_tool("list_notebooks", {"slot": 1})
        assert local_with_slot.is_error and "local tools" in _text(local_with_slot)
        slots = await client.call_tool("list_slots", {})
        assert slots.structured_content == {"slots": [{"slot": 1, "connected": True},
                                                      {"slot": 2, "connected": True}], "default_slot": None}
    asyncio.run(_session(tmp_path, registry, body))


def test_running_server_discovers_new_slot_without_reconnect(tmp_path):
    a, b = _accounts(tmp_path, "one", "two")
    registry = registry_file(tmp_path, (a,))

    async def body(client):
        first = await client.call_tool("list_slots", {})
        assert [s["slot"] for s in first.structured_content["slots"]] == [1]
        missing = await client.call_tool("get_balance", {"slot": 2})
        assert missing.is_error and "unknown account slot" in _text(missing)
        registry_file(tmp_path, (a, b))  # Synthetic registry write, not Google authorization.
        later = await client.call_tool("list_slots", {})
        assert [s["slot"] for s in later.structured_content["slots"]] == [1, 2]
        usage = await client.call_tool("get_balance", {"slot": 2})
        assert not usage.is_error and "account=two" in _text(usage)
    asyncio.run(_session(tmp_path, registry, body))


def test_modern_client_envelope_reaches_explicit_slots(tmp_path):
    a, b = _accounts(tmp_path, "one", "two")
    registry = registry_file(tmp_path, (a, b))

    async def on_progress(progress, total, message):
        pass

    async def body(client):
        two = await client.call_tool("get_balance", {"slot": 2}, progress_callback=on_progress)
        assert not two.is_error, _text(two)
        assert "account=two" in _text(two)
        one = await client.call_tool("get_balance", {"slot": 1})
        assert not one.is_error and "account=one" in _text(one)
    asyncio.run(_session(tmp_path, registry, body, discover=True))


def test_failing_slot_reports_partial_error_not_zero_balance(tmp_path):
    good = _accounts(tmp_path, "one")[0]
    broken = acct(tmp_path, "broken")
    authorize_offline(broken)
    registry = registry_file(tmp_path, (good, broken))

    async def body(client):
        aggregate = await client.call_tool("get_balance", {})
        data = aggregate.structured_content
        assert [r["slot"] for r in data["slots"]] == [1]
        assert data["partial_errors"] == [{"slot": 2, "error": "account query failed"}]
        assert data["complete"] is False and not aggregate.is_error
    asyncio.run(_session(tmp_path, registry, body))


def test_unconfigured_registry_exits_2_without_serving(tmp_path):
    home = tmp_path / "host-home"
    home.mkdir()
    result = subprocess.run([sys.executable, "-B", "-P", "-m", "mpcolab.mcp_server"], stdin=subprocess.DEVNULL,
                            env=child_env(HOME=str(home)), capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert result.stderr.strip() == "colab: Colab account registry is not configured"
    assert result.stdout == ""


def test_server_identity_and_permission_rule():
    assert SERVER_NAME == "colab"
    assert PERMISSION_RULE == "mcp__colab__*"
