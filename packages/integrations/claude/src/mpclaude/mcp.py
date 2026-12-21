"""Read-only MCP inventory with Claude CLI reconciliation of explicitly owned names."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from mpcore.fs import file_lock, write_file_locked
from mpcore.plugin_manifest import (
    CLAUDE_MCP_OWNERSHIP_FILENAME,
    claude_mcp_lock_path,
    claude_mcp_ownership_path,
)
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import ApplyReport, PlanAction, ReconcilePlan, ResourceItem
from mpcore.reconcile import Reconciler as ReconcileEngine


_SECRET_NAME = re.compile(
    r"authorization|cookie|credential|token|secret|password|passwd|api[-_ ]?key|access[-_ ]?key"
    r"|private[-_ ]?key|(?:^|[-_])auth$|^--?key$",
    re.IGNORECASE,
)
_ENV_REFERENCE = re.compile(r"(?:(?:bearer|basic)[ \t]+)?\$\{[A-Za-z_][A-Za-z0-9_]*\}", re.IGNORECASE | re.ASCII)
_AUTH_VALUE = re.compile(r"(?:^|[\s=:])(?:bearer|basic)\s+\S", re.IGNORECASE)
_ARG_ASSIGNMENT = re.compile(r"(?<![^\s=])([\w.-]+)(?=([ \t]*[=:][ \t]*|[ \t]+))")
_UNSAFE_ARGV = "MCP credentials in command arguments must use upstream environment references."
CLI_TIMEOUT = 90.0

# The user-scope servers this platform ships. The shape is the on-disk form after Claude Code
# normalizes `add-json` input: stdio entries carry `args` and `env` explicitly.
MANAGED_SERVERS: dict[str, dict[str, Any]] = {
    "colab": {"type": "stdio", "command": "colab-multi-mcp", "args": [], "env": {}},
    "canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}},
    "ConceptKnowledge": {"type": "stdio", "command": "kb-mcp-server", "args": [], "env": {}},
    "ConceptExplain": {"type": "stdio", "command": "explain-mcp-server", "args": [], "env": {}},
    "compute": {"type": "http", "url": "http://127.0.0.1:8850/mcp/compute"},
}
MANAGED_PURPOSE = {
    "colab": "Google Colab 远程 GPU/TPU 算力与代码执行代理",
    "canvas": "Canvas LMS 统一托管 API（密钥隔离在 ~/.config/canvas-api，读写分级审批）",
    "ConceptKnowledge": "个人知识库：仅在用户明确要求时读取或写入当前任务相关内容",
    "ConceptExplain": "概念讲解候选：提交当前轮的明确概念理解请求，由宿主验证后受理",
    "compute": "确定性多引擎数学计算（SymPy/SciPy、SageMath+FriCAS、Lean 4 编译与交互 Goal）与可执行制品库",
}
_ALLOWED_SPEC_FIELDS = frozenset({"type", "command", "args", "env", "headers", "url"})


def _check_argv_credentials(spec: dict[str, Any]) -> None:
    unknown = set(spec) - _ALLOWED_SPEC_FIELDS
    if unknown:
        raise ValueError(f"Unsupported MCP declaration fields: {', '.join(sorted(unknown))}")
    for section in ("headers", "env"):
        binding = spec.get(section, {})
        if not isinstance(binding, dict):
            raise ValueError("MCP headers and environment must be mappings.")
        for name, value in binding.items():
            if (not isinstance(value, str)
                    or (_SECRET_NAME.search(name) or _AUTH_VALUE.search(value))
                    and not _ENV_REFERENCE.fullmatch(value)):
                raise ValueError(_UNSAFE_ARGV)

    args = spec.get("args", [])
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError("MCP command arguments must be a list of strings.")
    for index, arg in enumerate(args):
        binding = next((match for match in _ARG_ASSIGNMENT.finditer(arg) if _SECRET_NAME.search(match[1])), None)
        if binding is not None:
            if not _ENV_REFERENCE.fullmatch(arg[binding.end(2):]):
                raise ValueError(_UNSAFE_ARGV)
        elif re.fullmatch(r"[\w.-]+:?", arg) and _SECRET_NAME.search(arg):
            if index + 1 >= len(args) or not _ENV_REFERENCE.fullmatch(args[index + 1]):
                raise ValueError(_UNSAFE_ARGV)
        elif _AUTH_VALUE.search(arg) and not _ENV_REFERENCE.fullmatch(arg):
            raise ValueError(_UNSAFE_ARGV)

    for value in [spec.get("url", ""), *args]:
        if not isinstance(value, str):
            raise ValueError("MCP URL must be a string.")
        if "://" not in value:
            continue
        try:
            url = urlsplit(value)
        except ValueError:
            raise ValueError("Invalid MCP URL.") from None
        if url.username is not None or any(
            _SECRET_NAME.search(key) and not _ENV_REFERENCE.fullmatch(item)
            for key, item in parse_qsl(url.query, keep_blank_values=True)
        ):
            raise ValueError(_UNSAFE_ARGV)


class McpRegistryReconciler:
    """Observe Claude's user registry directly; use its native CLI for writes only.

    ``config_dir`` is the explicit ``CLAUDE_CONFIG_DIR``. When it is None the registry is
    ``<home>/.claude.json`` and the CLI inherits the environment without that variable, matching
    Claude Code's own resolution (setting it to the home directory would move its backups and
    settings lookups).
    """

    def __init__(
        self, config_dir: Path | str | None, desired: Mapping[str, Mapping[str, Any]], *,
        managed_names: Sequence[str] = (), runner: Callable[[Sequence[str]], ProcessResult] | None = None,
        claude_bin: str = "claude", home: Path | str | None = None, timeout: float = CLI_TIMEOUT,
    ) -> None:
        self._explicit = config_dir is not None
        base = Path(config_dir) if config_dir is not None else Path(home or Path.home())
        self._config_dir = base.absolute()
        self._lock = claude_mcp_lock_path(
            config_dir=self._config_dir if self._explicit else None,
            home=None if self._explicit else self._config_dir,
        )
        self._timeout = timeout
        self._runner = runner or self._run_native
        self._bin = claude_bin
        self._managed = frozenset(managed_names)
        self._desired = {
            name: self._normalize(spec)
            for name, spec in json.loads(json.dumps(desired, allow_nan=False)).items()
        }
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) for name in self._desired.keys() | self._managed):
            raise ValueError("Invalid MCP server name.")
        self._engine = ReconcileEngine()

    def inspect(self) -> tuple[ResourceItem, ...]:
        """Read the user-scope configuration without probing MCP server health."""
        try:
            document = json.loads((self._config_dir / ".claude.json").read_bytes())
        except FileNotFoundError:
            return ()
        if not isinstance(document, dict) or not isinstance(servers := document.get("mcpServers", {}), dict):
            raise ValueError("Invalid Claude user MCP registry.")
        return tuple(ResourceItem(id=name, desired_state=self._normalize(spec), managed=name in self._managed)
                     for name, spec in sorted(servers.items()))

    def plan(self) -> ReconcilePlan:
        adapter = _RegistryAdapter(self.inspect, self._apply_action, self._verify)
        return self._engine.plan(adapter, self._items())

    def apply(self, *, dry_run: bool = False) -> ApplyReport:
        if dry_run:
            observed = self.inspect()
            adapter = _RegistryAdapter(lambda: observed, self._apply_action, self._verify)
            desired = self._items()
            report = self._engine.apply(adapter, desired, dry_run=True)
            return report.model_copy(update={"verified": report.verified and self._verify(desired, observed=observed)})
        with file_lock(self._lock):
            observed = self.inspect()
            current = {item.id: item for item in observed}
            desired = self._items()
            added: set[str] = set()
            adapter = _RegistryAdapter(lambda: observed, partial(self._apply_action, current=current, added=added),
                                       partial(self._verify, added=added))
            try:
                for action in self._engine.plan(adapter, desired).actions:
                    if action.op in {"add", "update"}:
                        _check_argv_credentials(action.payload)
                        if action.op == "update":
                            _check_argv_credentials(current[action.id].desired_state)
            except ValueError as exc:
                return ApplyReport(adapter_name=adapter.name, verified=False, errors=[str(exc)])
            return self._engine.apply(adapter, desired)

    @staticmethod
    def _normalize(spec: Any) -> dict[str, Any]:
        if not isinstance(spec, dict):
            raise ValueError("MCP server specification must be an object.")
        normalized = dict(spec)
        if "command" in spec and spec.get("type", "stdio") == "stdio":
            normalized.setdefault("args", [])
        return normalized

    def _items(self) -> list[ResourceItem]:
        return [ResourceItem(id=name, desired_state=deepcopy(spec)) for name, spec in self._desired.items()]

    def _verify(
        self, desired: Sequence[ResourceItem], *, observed: Sequence[ResourceItem] | None = None,
        added: set[str] | None = None,
    ) -> bool:
        by_name = {item.id: item for item in (self.inspect() if observed is None else observed)}
        return all((live := by_name.get(item.id)) is not None and (live.managed or item.id in (added or ()))
                   and live.desired_state == item.desired_state for item in desired)

    def remove(self) -> ApplyReport:
        """Remove every desired name that is registered and explicitly managed; verify absence."""
        errors: list[str] = []
        with file_lock(self._lock):
            for item in self.inspect():
                if item.id not in self._desired or not item.managed:
                    continue
                try:
                    self._run("remove", item.id, "--scope", "user")
                except RuntimeError as exc:
                    errors.append(f"{item.id}: {exc}")
            remaining = {item.id for item in self.inspect()} & set(self._desired) & self._managed
        errors.extend(f"{name}: still registered" for name in sorted(remaining) if not any(
            err.startswith(f"{name}:") for err in errors))
        return ApplyReport(adapter_name=_RegistryAdapter.name, verified=not errors, errors=errors)

    def _run_native(self, argv: Sequence[str]) -> ProcessResult:
        env = dict(os.environ)
        if self._explicit:
            env["CLAUDE_CONFIG_DIR"] = str(self._config_dir)
        else:
            env.pop("CLAUDE_CONFIG_DIR", None)
        return run_argv(argv, env=env, timeout=self._timeout)

    def _run(self, *args: str) -> None:
        result = self._runner([self._bin, "mcp", *args])
        if result.timed_out or result.returncode != 0:
            raise RuntimeError("Claude MCP command failed.")

    def _add(self, name: str, spec: dict[str, Any]) -> None:
        self._run("add-json", name, json.dumps(spec, allow_nan=False), "--scope", "user")

    def _apply_action(
        self, action: PlanAction, *, current: Mapping[str, ResourceItem], added: set[str],
    ) -> None:
        live = next((item for item in self.inspect() if item.id == action.id), None)
        if live != current.get(action.id):
            raise PermissionError("MCP registration changed since preflight.")
        if action.op == "add":
            self._add(action.id, action.payload)
            added.add(action.id)
            return
        if action.op != "update" or live is None or not live.managed:
            raise PermissionError("MCP action lacks explicit ownership.")
        try:
            self._run("remove", action.id, "--scope", "user")
            self._add(action.id, action.payload)
        except Exception:
            if not any(item.id == action.id for item in self.inspect()):
                try:
                    self._add(action.id, live.desired_state)
                except Exception:
                    raise RuntimeError("MCP update failed and the prior registration could not be restored.") from None
            raise


class _RegistryAdapter:
    name = "claude-user-mcp"

    def __init__(self, inspect, apply_action, verify) -> None:
        self.inspect = inspect
        self.apply_action = apply_action
        self.verify = verify


def managed_descriptions(
    declared: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    """Return managed MCP server names mapped to their purpose (dynamic when ``declared`` is supplied)."""
    if declared is None:
        return dict(MANAGED_PURPOSE)
    out: dict[str, str] = {}
    for name, spec in declared.items():
        purpose = spec.get("purpose") if isinstance(spec, Mapping) else None
        if isinstance(purpose, str) and purpose.strip():
            out[str(name)] = purpose.strip()
        elif name in MANAGED_PURPOSE:
            out[str(name)] = MANAGED_PURPOSE[name]
        else:
            out[str(name)] = ""
    return out


def managed_registry(home: str | None = None, names: Sequence[str] = ()) -> McpRegistryReconciler:
    """Reconciler for the platform's managed servers (or the named subset) honouring CLAUDE_CONFIG_DIR."""
    configured = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip() or None
    wanted = {name: MANAGED_SERVERS[name] for name in (names or MANAGED_SERVERS)}
    return McpRegistryReconciler(configured, wanted, managed_names=tuple(wanted), home=home)


def sync_servers(names: Sequence[str], *, check: bool = False, uninstall: bool = False) -> tuple[str, list[str]]:
    """Register, verify or remove a subset of the managed servers; return (status, messages)."""
    registry = managed_registry(names=names)
    if check:
        current = {item.id: item.desired_state for item in registry.inspect()}
        missing = [name for name in names if current.get(name) != MANAGED_SERVERS[name]]
        if uninstall:
            present = [name for name in names if name in current]
            return ("changed" if present else "ok"), [f"would remove {name}" for name in present]
        return ("changed" if missing else "ok"), [f"user-scope MCP entry {name} is missing or differs" for name in missing]
    report = registry.remove() if uninstall else registry.apply()
    if report.errors or not report.verified:
        return "failed", list(report.errors) or ["MCP registration not verified"]
    return "ok", []


_OWNERSHIP_FILENAME = CLAUDE_MCP_OWNERSHIP_FILENAME
_UNMANAGED_HINT = " (remove the existing entry from ~/.claude.json or let mactrl own it)"


def default_ownership_path(
    *,
    config_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the ownership ledger path recording which MCP entries this reconciler previously managed."""
    return claude_mcp_ownership_path(config_dir=config_dir, env=env)


def _load_owned_names(path: Path) -> set[str]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return set()
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid MCP ownership ledger at {path}: expected JSON object.")
    names = parsed.get("managed", [])
    if not isinstance(names, list) or any(not isinstance(item, str) or not item for item in names):
        raise ValueError(f"Invalid MCP ownership ledger at {path}: 'managed' must be a list of strings.")
    return set(names)


def _save_owned_names(path: Path, names: Sequence[str]) -> None:
    payload = (json.dumps({"managed": sorted(set(names))}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    write_file_locked(path, payload, mode="atomic", file_mode=0o600)


def _strip_manifest_metadata(declared: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    cleaned: dict[str, dict[str, Any]] = {}
    for name, spec in declared.items():
        if not isinstance(spec, Mapping):
            raise ValueError(f"MCP server specification for {name!r} must be a mapping.")
        cleaned[str(name)] = {k: v for k, v in spec.items() if k != "purpose"}
    return cleaned


def sync_declared_servers(
    declared: Mapping[str, Mapping[str, Any]],
    *,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    ownership_path: Path | str | None = None,
    previously_managed: Sequence[str] | None = None,
    dry_run: bool = False,
    runner: Callable[[Sequence[str]], ProcessResult] | None = None,
    claude_bin: str = "claude",
    timeout: float = CLI_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Reconcile MCP servers declared by enabled plugins and remove entries of disabled plugins.

    ``declared`` maps server names to their Claude MCP specifications for currently enabled
    plugins only. Previously managed entries omitted from ``declared`` (as tracked in
    ``ownership_path`` and/or ``previously_managed``) are unregistered, while user-added entries
    that were never managed by this reconciler are left untouched (and unmanaged name collisions
    fail closed).
    """
    source_env = os.environ if env is None else env
    resolved_config: Path | str | None = config_dir
    if resolved_config is None:
        env_cfg = (source_env.get("CLAUDE_CONFIG_DIR") or "").strip()
        resolved_config = env_cfg or None
    resolved_home: Path | str | None = home if home is not None else (source_env.get("HOME") or None)
    ledger_path = (
        Path(ownership_path).expanduser().absolute()
        if ownership_path is not None
        else default_ownership_path(config_dir=resolved_config, env=source_env)
    )

    desired = _strip_manifest_metadata(declared)
    persisted_owned = _load_owned_names(ledger_path)
    prior_owned = set(persisted_owned) | set(previously_managed or ())
    to_remove = sorted(prior_owned - set(desired))

    # Only names already tracked as managed (from prior runs or explicit callers) may be updated;
    # new names colliding with an existing unmanaged user entry fail closed in McpRegistryReconciler.
    updatable_names = tuple(sorted(prior_owned))
    apply_reconciler = McpRegistryReconciler(
        resolved_config,
        desired,
        managed_names=updatable_names,
        runner=runner,
        claude_bin=claude_bin,
        home=resolved_home,
        timeout=timeout,
    )

    observed = {item.id: item.desired_state for item in apply_reconciler.inspect()}
    remove_present = [name for name in to_remove if name in observed]

    if dry_run:
        plan = apply_reconciler.plan()
        pending_apply = [action.id for action in plan.actions if action.op in {"add", "update"}]
        blocked = [
            f"{action.id}: {action.reason}{_UNMANAGED_HINT}"
            for action in plan.actions
            if action.op == "noop" and action.reason == "existing resource is unmanaged"
        ]
        actions = [
            *[f"would register {name}" for name in pending_apply],
            *[f"would remove {name}" for name in remove_present],
        ]
        if blocked:
            return {
                "status": "failed",
                "actions": actions,
                "errors": blocked,
                "registered": [],
                "removed": [],
                "verified": False,
            }
        return {
            "status": "changed" if actions else "ok",
            "actions": actions,
            "errors": [],
            "registered": [],
            "removed": [],
            "verified": not actions,
        }

    errors: list[str] = []
    actions: list[str] = []
    registered: list[str] = []
    removed: list[str] = []

    if desired:
        plan_before = apply_reconciler.plan()
        blocked_before = [
            f"{action.id}: {action.reason}{_UNMANAGED_HINT}"
            for action in plan_before.actions
            if action.op == "noop" and action.reason == "existing resource is unmanaged"
        ]
        planned_ids = [action.id for action in plan_before.actions if action.op in {"add", "update"}]
        apply_report = apply_reconciler.apply(dry_run=False)
        if blocked_before:
            errors.extend(blocked_before)
        if apply_report.errors:
            errors.extend(apply_report.errors)
        elif not apply_report.verified and not blocked_before:
            errors.append("MCP registration not verified")
        elif not errors and planned_ids:
            registered.extend(planned_ids)
            actions.extend(f"registered {name}" for name in planned_ids)

    still_owned: set[str] = set()
    if desired and not errors:
        still_owned.update(desired)
    else:
        # Keep any already-owned names that are still desired so retries can finish updating them.
        still_owned.update(prior_owned & set(desired))

    if remove_present:
        remove_specs = {name: observed[name] for name in remove_present}
        remove_reconciler = McpRegistryReconciler(
            resolved_config,
            remove_specs,
            managed_names=tuple(remove_present),
            runner=runner,
            claude_bin=claude_bin,
            home=resolved_home,
            timeout=timeout,
        )
        remove_report = remove_reconciler.remove()
        after_remove = {item.id for item in remove_reconciler.inspect()}
        for name in remove_present:
            if name not in after_remove:
                removed.append(name)
                actions.append(f"removed {name}")
            else:
                still_owned.add(name)
        if remove_report.errors or not remove_report.verified:
            errors.extend(remove_report.errors or ["MCP removal not verified"])

    # Persist ownership ledger whenever ownership state changed or ledger does not exist yet
    # (never write when nothing is declared and nothing was previously owned).
    if still_owned != persisted_owned or (still_owned and not ledger_path.exists()):
        _save_owned_names(ledger_path, sorted(still_owned))

    if errors:
        return {
            "status": "failed",
            "actions": actions,
            "errors": errors,
            "registered": registered,
            "removed": removed,
            "verified": False,
        }
    return {
        "status": "changed" if actions else "ok",
        "actions": actions,
        "errors": [],
        "registered": registered,
        "removed": removed,
        "verified": True,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """`mpclaude-mcp [sync|install|uninstall|list] [--dry-run|--check] [--json]`: reconcile user-scope MCP servers."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="mpclaude-mcp", description="Manage the platform's user-scope MCP servers.")
    parser.add_argument("action", nargs="?", choices=("sync", "install", "uninstall", "list"), default="sync")
    parser.add_argument("--home", help="home directory holding .claude.json when CLAUDE_CONFIG_DIR is unset")
    parser.add_argument("--declared-json", help="path to JSON mapping enabled plugin MCP server names to specs")
    parser.add_argument("--ownership-file", help="override path for the managed MCP ownership ledger")
    parser.add_argument("--dry-run", "--check", dest="dry_run", action="store_true",
                        help="report planned changes without mutating .claude.json")
    parser.add_argument("--json", action="store_true", help="emit machine-readable phase result JSON")
    args = parser.parse_args(argv)
    declared_json_path = args.declared_json or (os.environ.get("MACTRL_DECLARED_MCP_JSON") or "").strip() or None
    if declared_json_path and args.action != "list":
        try:
            raw_declared = json.loads(Path(declared_json_path).read_text(encoding="utf-8"))
            if not isinstance(raw_declared, dict):
                raise ValueError("--declared-json must contain a JSON object.")
            if args.action == "uninstall":
                raw_declared = {}
            outcome = sync_declared_servers(
                raw_declared,
                home=args.home,
                ownership_path=args.ownership_file,
                dry_run=args.dry_run,
            )
        except (ValueError, OSError, RuntimeError) as exc:
            if args.json:
                print(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": []}, ensure_ascii=False))
            else:
                print(f"mpclaude-mcp: {exc}", file=sys.stderr)
            return 1
        if outcome["status"] == "failed":
            err_msg = "; ".join(outcome["errors"]) or f"MCP {args.action} failed"
            if args.json:
                print(json.dumps({"status": "failed", "message": err_msg, "actions": outcome["actions"], "warnings": []}, ensure_ascii=False))
            else:
                print(f"MCP {args.action} failed: {err_msg}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"status": outcome["status"], "actions": outcome["actions"], "warnings": []}, ensure_ascii=False))
        else:
            summary = ", ".join(outcome["actions"]) if outcome["actions"] else "MCP servers current."
            print(summary)
        return 0
    registry = managed_registry(args.home)
    try:
        if args.action == "list":
            items = registry.inspect()
            if args.json:
                print(json.dumps({
                    "servers": [
                        {
                            "name": item.id,
                            "spec": item.desired_state,
                            "managed": item.id in MANAGED_SERVERS,
                        }
                        for item in items
                    ]
                }, ensure_ascii=False, indent=2))
                return 0
            if not items:
                print("No user-scope MCP servers.")
            for item in items:
                spec = item.desired_state
                where = spec.get("url") or spec.get("command") or ""
                owner = "managed" if item.id in MANAGED_SERVERS else "manual"
                print(f"  {item.id}  [{spec.get('type', '?')}] {where}  ({owner})")
            return 0
        if args.action == "uninstall":
            if args.dry_run:
                present = [item.id for item in registry.inspect() if item.id in MANAGED_SERVERS and item.managed]
                status = "changed" if present else "ok"
                actions = [f"would remove {name}" for name in present]
                if args.json:
                    print(json.dumps({"status": status, "actions": actions, "warnings": []}, ensure_ascii=False))
                else:
                    print(f"Would remove MCP servers: {', '.join(present)}." if present else "No managed MCP servers to remove.")
                return 0
            report = registry.remove()
        elif args.dry_run:
            plan = registry.plan()
            pending = [action.id for action in plan.actions if action.op in {"add", "update"}]
            status = "changed" if pending else "ok"
            actions = [f"would register {name}" for name in pending]
            if args.json:
                print(json.dumps({"status": status, "actions": actions, "warnings": []}, ensure_ascii=False))
            elif pending:
                print(f"Would register MCP servers: {', '.join(pending)}.")
            else:
                print(f"MCP servers current: {', '.join(MANAGED_SERVERS)}.")
            return 0
        else:
            report = registry.apply()
    except (ValueError, OSError, RuntimeError) as exc:
        if args.json:
            print(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": []}, ensure_ascii=False))
        else:
            print(f"mpclaude-mcp: {exc}", file=sys.stderr)
        return 1
    if report.errors or not report.verified:
        err_msg = "; ".join(report.errors) or f"MCP {args.action} not verified"
        if args.json:
            print(json.dumps({"status": "failed", "message": err_msg, "actions": [], "warnings": []}, ensure_ascii=False))
        else:
            for error in report.errors:
                print(f"MCP {args.action} failed: {error}", file=sys.stderr)
            if not report.errors:
                print(f"MCP {args.action} failed: not verified", file=sys.stderr)
        return 1
    changed = bool(getattr(report, "applied", None))
    if args.json:
        verb = "removed" if args.action == "uninstall" else "registered"
        actions = [f"{verb} {name}" for name in MANAGED_SERVERS] if changed else []
        print(json.dumps({"status": "changed" if changed else "ok", "actions": actions, "warnings": []}, ensure_ascii=False))
    else:
        print(f"MCP servers {'removed' if args.action == 'uninstall' else 'current'}: {', '.join(MANAGED_SERVERS)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
