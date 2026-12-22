"""One public Colab MCP over isolated per-account upstream workers; no credential switching.

Every remote tool runs in the worker bound to exactly one numbered slot. Slots
never fail over to each other; aggregates report per-slot results and partial
errors instead of inventing values for failed slots.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid

from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from mpcore.process import ProcessResult, run_argv

from .plan import PYTHON_FLAGS, cli_plan
from .profiles import profile_check
from .slots import REGISTRY_ENV, Account, AccountError, Registry, SlotRegistry
from .tool_names import public_description, public_name, upstream_name

LOCAL_TOOLS = frozenset({
    "colab_notebook_create", "colab_notebook_list", "colab_notebook_read",
    "colab_notebook_add_cell", "colab_notebook_edit_cell", "colab_notebook_delete_cell",
    "colab_notebook_move_cell", "colab_notebook_clear_outputs", "colab_notebook_to_script",
    "colab_notebook_delete", "colab_local_footprint", "colab_local_cleanup",
})
AGGREGATES = frozenset({"colab_sessions", "colab_usage"})
WORKER_MODULE = "mpcolab.worker"
BACKEND_SHIM = Path(__file__).with_name("assets") / "colab-account-backend"
_WORKER_READ_TIMEOUT_S = 1800
_NO_SESSIONS = "[colab] No active sessions found on server."
_SESSION_LINE = re.compile(r"\[([^\]]+)\] (\S+) \| Hardware: .+ \| Shape: .+ \| Variant: .+")
_SLOT_SCHEMA = {
    "anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}],
    "default": None,
    "description": "Numbered Google account slot: 1, 2, 3, ...; no account aliases or automatic failover.",
}

LocalCall = Callable[[str, dict], Awaitable[Any]]


def error(message: str) -> types.CallToolResult:
    """Return an MCP error result carrying only the given credential-free message."""
    return types.CallToolResult(content=[types.TextContent(text=message)], isError=True)


def _forward_meta(meta: Any) -> dict | None:
    """Drop hop-by-hop `io.modelcontextprotocol/*` envelope keys before forwarding to an inner worker.

    The inner worker session negotiates its own protocol era and rejects foreign
    wire envelopes stamped by the outer client.
    """
    if not isinstance(meta, dict):
        return None
    kept = {k: v for k, v in meta.items() if not str(k).startswith("io.modelcontextprotocol/")}
    return kept or None


def worker_parameters(account: Account, inherited: Mapping[str, str]) -> StdioServerParameters:
    """Build the stdio launch plan for one account's upstream worker child."""
    _, env = cli_plan(account, ["sessions"], inherited)
    env.update({"COLAB_BIN": str(BACKEND_SHIM),
                "COLAB_ACCOUNT_PYTHON": sys.executable,
                "COLAB_MCP_WORKDIR": str(Path(inherited.get("COLAB_MCP_WORKDIR") or os.getcwd()).resolve()),
                "COLAB_MCP_DRIVE_DIR": str(account.home / ".config/colab-mcp/drive"),
                "COLAB_MCP_DRIVE": inherited.get("COLAB_MCP_DRIVE", "0")})
    if account.auth == "adc":
        env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    return StdioServerParameters(command=sys.executable, args=[*PYTHON_FLAGS, "-m", WORKER_MODULE],
                                 env=env, cwd=env["COLAB_MCP_WORKDIR"])


class Worker:
    """Actor that owns one worker's async contexts, keeping AnyIO cancel scopes task-local."""

    def __init__(self, parameters: StdioServerParameters) -> None:
        self.parameters = parameters
        self.queue: asyncio.Queue = asyncio.Queue()
        self.task: asyncio.Task | None = None
        self.generation = 0
        self._start_lock = asyncio.Lock()

    async def _run(self) -> None:
        active = None
        try:
            # Raw upstream stderr may contain HTTP/token payloads; never relay it.
            with open(os.devnull, "w") as errlog:
                async with stdio_client(self.parameters, errlog=errlog) as (reader, writer):
                    async with ClientSession(reader, writer) as client:
                        await client.initialize()
                        while True:
                            item = await self.queue.get()
                            if item is None:
                                break
                            method, args, kwargs, active = item
                            if active.cancelled():
                                active = None
                                continue
                            try:
                                result = await getattr(client, method)(*args, **kwargs)
                            except Exception:
                                if not active.done():
                                    active.set_exception(AccountError("account worker request failed"))
                                active = None
                                break
                            if not active.done():
                                active.set_result(result)
                            active = None
        except asyncio.CancelledError:
            raise
        except Exception:
            # Transport errors may embed upstream frames; pending callers get a fixed message below.
            pass
        finally:
            if active is not None and not active.done():
                active.set_exception(AccountError("account worker disconnected"))
            while not self.queue.empty():
                item = self.queue.get_nowait()
                if item is not None and not item[-1].done():
                    item[-1].set_exception(AccountError("account worker disconnected"))

    async def request(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Queue one ClientSession call, (re)starting the worker generation if it is not running."""
        async with self._start_lock:
            if self.task is None or self.task.done():
                self.generation += 1
                self.task = asyncio.create_task(self._run())
            future = asyncio.get_running_loop().create_future()
            await self.queue.put((method, args, kwargs, future))
        return await future

    async def close(self) -> None:
        """Stop the worker gracefully, cancelling it after a 10 second bound."""
        if self.task and not self.task.done():
            await self.queue.put(None)
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=10)
            except asyncio.TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)


def parse_session_names(result: Any) -> list[str]:
    """Parse upstream `colab_sessions` text into session names; errors never count as no sessions."""
    if not isinstance(result, types.CallToolResult) or result.is_error:
        raise AccountError("cannot verify active session list")
    names = []
    for block in result.content:
        if not isinstance(block, types.TextContent):
            raise AccountError("unexpected sessions response")
        for line in block.text.splitlines():
            if not line.strip() or line == _NO_SESSIONS:
                continue
            match = _SESSION_LINE.fullmatch(line)
            if match is None:
                raise AccountError("unrecognized active session list")
            names.append(match.group(1))
    return names


class Dispatcher:
    """Route public tool calls to local upstream tools or to the selected slot's worker."""

    def __init__(self, registry: Registry, catalog: Iterable[types.Tool], *, local_call: LocalCall,
                 worker_factory: Callable[[Account], Any] | None = None,
                 inherited: Mapping[str, str] | None = None) -> None:
        self.registry = registry
        self.catalog = {t.name: t for t in catalog}
        self.local_call = local_call
        self.inherited = dict(os.environ if inherited is None else inherited)
        self.worker_factory = worker_factory or (lambda a: Worker(worker_parameters(a, self.inherited)))
        self.workers: dict[str, Any] = {}
        self.continuations: dict[str, tuple[str, str, int, str]] = {}
        self.stop_locks: dict[tuple[str, Any], asyncio.Lock] = {}

    def _tool_scope(self, upstream: str) -> str:
        if upstream in LOCAL_TOOLS:
            return "local"
        return "aggregate" if upstream in AGGREGATES else "slot"

    def tools(self) -> list[types.Tool]:
        """Return the public catalog: upstream tools renamed, remote tools gaining `slot`, plus list_slots."""
        tools = []
        for original in self.catalog.values():
            tool = original.model_copy(deep=True)
            tool.name = public_name(tool.name)
            tool.description = public_description(tool.description or "")
            scope = self._tool_scope(original.name)
            if scope != "local":
                schema = deepcopy(tool.input_schema)
                if "slot" in schema.get("properties", {}):
                    raise AccountError("upstream slot field collides with dispatcher")
                schema.setdefault("properties", {})["slot"] = deepcopy(_SLOT_SCHEMA)
                tool.input_schema = schema
                tool.description = (tool.description or "") + (
                    " Without slot, returns per-slot results and partial_errors." if scope == "aggregate"
                    else " Select a slot explicitly if no default is configured; session/job state never crosses slots.")
                if scope == "aggregate":
                    # Aggregation introduces a new result shape; single-slot responses pass through unchanged.
                    tool.output_schema = None
            tools.append(tool)
        tools.append(types.Tool(
            name="list_slots",
            description="List connected Google account slots (1, 2, 3, ...); never authorizes or starts runtimes.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False}))
        return tools

    def _worker(self, account: Account) -> Any:
        if account.account_id not in self.workers:
            self.workers[account.account_id] = self.worker_factory(account)
        return self.workers[account.account_id]

    async def _invoke(self, account: Account, name: str, arguments: dict, *, input_responses: Any = None,
                      request_state: str | None = None, meta: Any = None) -> Any:
        worker = self._worker(account)
        try:
            return await worker.request("call_tool", name, arguments,
                                        input_responses=input_responses, request_state=request_state,
                                        meta=_forward_meta(meta), allow_input_required=True,
                                        read_timeout_seconds=_WORKER_READ_TIMEOUT_S)
        except Exception:
            raise AccountError("account worker request failed") from None

    async def _aggregate(self, name: str, args: dict) -> types.CallToolResult:
        async def one(account: Account) -> tuple[int, Any, bool]:
            try:
                result = await self._invoke(account, name, args)
                if not isinstance(result, types.CallToolResult):
                    raise AccountError("interactive input is not supported by aggregate queries")
                # The upstream CLI reports its errors as ERROR text, not isError.
                failed = result.is_error or any(
                    isinstance(c, types.TextContent) and c.text.startswith("ERROR") for c in result.content)
                return account.slot, result, failed
            except Exception:
                return account.slot, None, True

        responses = await asyncio.gather(*(one(a) for a in self.registry.accounts))
        rows, failures = [], []
        for slot, result, failed in responses:
            if failed:
                failures.append({"slot": slot, "error": "account query failed"})
            else:
                rows.append({"slot": slot, "result": result.model_dump(mode="json", by_alias=True, exclude_none=True)})
        payload = {"slots": rows, "partial_errors": failures, "complete": not failures}
        return types.CallToolResult(content=[types.TextContent(text=json.dumps(payload, ensure_ascii=False))],
                                    structuredContent=payload, isError=not rows and bool(failures))

    def _list_slots(self, args: dict) -> types.CallToolResult:
        if args:
            raise AccountError("colab_accounts takes no arguments")
        # Local check only (ADC file + matching identity receipt); a Keychain slot is reported connected.
        payload = {"slots": [{"slot": a.slot, "connected": profile_check(a)[0] is not False}
                             for a in self.registry.accounts],
                   "default_slot": self.registry.resolve().slot if self.registry.default_account else None}
        return types.CallToolResult(content=[types.TextContent(text=json.dumps(payload))], structuredContent=payload)

    async def _stop(self, account: Account, args: dict) -> Any:
        lock = self.stop_locks.setdefault((account.account_id, args.get("session")), asyncio.Lock())
        async with lock:
            before = parse_session_names(await self._invoke(account, "colab_sessions", {}))
            session = args.get("session")
            if session is None:
                named = [s for s in before if s != "?"]
                if len(named) != 1:
                    raise AccountError("stop requires one unique named session")
                session = named[0]
            if before.count(session) != 1:
                raise AccountError("session is not active in the selected account")
            result = await self._invoke(account, "colab_stop", {**args, "session": session})
            after = parse_session_names(await self._invoke(account, "colab_sessions", {}))
            if session in after:
                raise AccountError("session remains active after stop")
            return result

    async def call(self, name: str, arguments: dict | None = None, *, input_responses: Any = None,
                   request_state: str | None = None, meta: Any = None) -> Any:
        """Dispatch one public or upstream-named tool call; failures become credential-free error results."""
        name = upstream_name(name)
        args = dict(arguments or {})
        try:
            if name == "colab_accounts":
                return await asyncio.to_thread(self._list_slots, args)
            if name not in self.catalog:
                raise AccountError("unknown tool")
            if "account" in args:
                # Not in any published schema; forwarding it would silently run in the default slot.
                raise AccountError("account selection is not supported; use slot")
            scope = self._tool_scope(name)
            if scope == "local":
                if "slot" in args:
                    raise AccountError("local tools do not select a Google account")
                return await self.local_call(name, args)
            slot = args.pop("slot", None)
            alias = None if slot is None else self.registry.resolve_slot(slot).account_id
            if request_state:
                binding = self.continuations.get(request_state)
                if not binding:
                    raise AccountError("unknown or expired input continuation")
                bound_alias, bound_tool, generation, upstream_state = binding
                if bound_tool != name or alias not in {None, bound_alias}:
                    raise AccountError("input continuation belongs to another account/tool")
                alias = bound_alias
                if self._worker(self.registry.resolve(alias)).generation != generation:
                    raise AccountError("worker restarted; input continuation is no longer valid")
            else:
                upstream_state = None
            if scope == "aggregate" and alias is None and not request_state:
                return await self._aggregate(name, args)
            account = self.registry.resolve(alias)
            if name == "colab_stop":
                result = await self._stop(account, args)
            else:
                result = await self._invoke(account, name, args, input_responses=input_responses,
                                            request_state=upstream_state, meta=meta)
            if isinstance(result, types.InputRequiredResult):
                token = uuid.uuid4().hex
                self.continuations[token] = (account.account_id, name, self._worker(account).generation,
                                             result.request_state)
                result = result.model_copy(update={"request_state": token})
            if request_state:
                self.continuations.pop(request_state, None)
            return result
        except AccountError as exc:
            return error(str(exc))
        except Exception:
            # Transport exceptions can include arguments, auth or upstream frames.
            return error("account worker request failed")

    async def close(self) -> None:
        """Close every started worker."""
        await asyncio.gather(*(w.close() for w in self.workers.values()))


# ── Slot-addressed single-shot CLI operations (workspace Colab card) ────

CLI_TIMEOUT_MAX_S = 600.0


class CliWorker:
    """Run the official Colab CLI as one registry account, or return that account's isolated plan.

    Operations: ``cli {args, timeout}`` -> ``{returncode, stdout, stderr}`` (``returncode`` is None
    on timeout) and ``cli_plan {args}`` -> ``{argv, env, ssh_identity}``. The child always reloads
    the same registry file, so the plan never switches credentials.
    """

    def __init__(self, account: Account, registry_path: Path, *,
                 runner: Callable[..., ProcessResult] = run_argv) -> None:
        self._account = account
        self._env = {**os.environ, REGISTRY_ENV: str(Path(registry_path).absolute())}
        self._runner = runner

    def _plan(self, payload: Any) -> tuple[list[str], dict[str, str]]:
        args = payload.get("args") if isinstance(payload, Mapping) else None
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            raise ValueError("Colab CLI args must be a nonempty list of strings")
        return cli_plan(self._account, list(args), self._env)

    def run(self, operation_id: str, payload: Any) -> dict[str, Any]:
        """Execute one operation; unknown operations raise ValueError."""
        if operation_id == "cli_plan":
            argv, env = self._plan(payload)
            identity = self._account.ssh_identity
            return {"argv": argv, "env": env, "ssh_identity": str(identity) if identity else None}
        if operation_id == "cli":
            argv, env = self._plan(payload)
            timeout = payload.get("timeout", 15.0)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= CLI_TIMEOUT_MAX_S:
                raise ValueError("Colab CLI timeout must be within (0, 600] seconds")
            result = self._runner(argv, env=env, timeout=float(timeout))
            return {"returncode": None if result.timed_out else result.returncode,
                    "stdout": result.stdout.decode("utf-8", "replace"),
                    "stderr": result.stderr.decode("utf-8", "replace")}
        raise ValueError(f"unsupported Colab operation: {operation_id}")


class ColabDispatcher:
    """Resolve a numbered slot to its account and run one operation in a worker bound to it."""

    def __init__(self, registry: SlotRegistry, worker_factory: Callable[[Account, Path], Any],
                 evidence_store: Any = None) -> None:
        # evidence_store is accepted for the workspace card interface; single-shot CLI
        # operations carry no continuation state to record.
        self._registry = registry
        self._factory = worker_factory
        self._evidence = evidence_store

    def dispatch_with_slot(self, slot: int | None, operation_id: str, payload: Any) -> tuple[int, Any]:
        """Return (resolved slot, operation result); the slot never falls back to another account."""
        account = self._registry.account(slot)
        worker = self._factory(account, self._registry.path)
        try:
            return account.slot, worker.run(operation_id, payload)
        finally:
            close = getattr(worker, "close", None)
            if callable(close):
                close()
