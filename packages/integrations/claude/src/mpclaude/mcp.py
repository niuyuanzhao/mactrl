"""Read-only MCP inventory with Claude CLI reconciliation of explicitly owned names."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mpcore.claude_settings import McpRegistryReconciler, reconcile_mcp_registry

# The user-scope servers this platform ships. The shape is the on-disk form after Claude Code
# normalizes `add-json` input: stdio entries carry `args` and `env` explicitly.
MANAGED_SERVERS: dict[str, dict[str, Any]] = {
    "colab": {"type": "stdio", "command": "colab-multi-mcp", "args": [], "env": {}},
    "canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}},
    "ConceptKnowledge": {"type": "stdio", "command": "kb-mcp-server", "args": [], "env": {}},
    "ConceptExplain": {"type": "stdio", "command": "explain-mcp-server", "args": [], "env": {}},
    "compute": {"type": "http", "url": "http://127.0.0.1:8850/mcp/compute"},
    "webui": {"type": "http", "url": "http://127.0.0.1:8850/mcp/webui"},
}
# Registered by the phase of the feature they belong to, only while that feature is configured.
OPTIONAL_SERVERS: dict[str, dict[str, Any]] = {
    "memory": {"type": "stdio", "command": "mpclaude-memory-mcp", "args": [], "env": {}},
}
MANAGED_PURPOSE = {
    "colab": "Google Colab 远程 GPU/TPU 算力与代码执行代理",
    "canvas": "Canvas LMS 统一托管 API（密钥隔离在 ~/.config/canvas-api，读写分级审批）",
    "ConceptKnowledge": "个人知识库：仅在用户明确要求时读取或写入当前任务相关内容",
    "ConceptExplain": "概念讲解候选：提交当前轮的明确概念理解请求，由宿主验证后受理",
    "compute": "确定性多引擎数学计算（SymPy/SciPy、SageMath+FriCAS、Lean 4 编译与交互 Goal）与可执行制品库",
    "webui": "操作工作台网页：把文件开到用户正在看的设备上，并查明哪台设备真的显示了",
    "memory": "个人记忆：跨项目的规矩、技能和历史对话，可逐条查看、修改和撤回",
}


def managed_descriptions(declared: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, str]:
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
    wanted = {name: (MANAGED_SERVERS | OPTIONAL_SERVERS)[name] for name in names}
    outcome = reconcile_mcp_registry(
        wanted,
        mode="uninstall" if uninstall else "sync",
        managed_names=tuple(wanted),
        dry_run=check,
    )
    if outcome["status"] == "failed":
        return "failed", list(outcome["errors"]) or ["MCP registration not verified"]
    if check:
        if uninstall:
            return outcome["status"], list(outcome["actions"])
        missing = [a.removeprefix("would register ") for a in outcome["actions"] if a.startswith("would register ")]
        return outcome["status"], [f"user-scope MCP entry {name} is missing or differs" for name in missing]
    return "ok", []


def sync_optional(name: str, *, wanted: bool, check: bool = False) -> tuple[bool, str]:
    """Register or remove one optional server; return (changed, error).

    A server of that name running another program belongs to somebody else: it is never replaced or removed.
    """
    spec = OPTIONAL_SERVERS[name]
    home = os.environ.get("HOME") or None
    configured = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip() or None
    registry = McpRegistryReconciler(configured, {name: spec}, managed_names=(name,), home=home)
    present = next((item.desired_state for item in registry.inspect() if item.id == name), None)
    if present is not None and present.get("command") != spec["command"]:
        return False, f"another MCP server is already called {name}; rename or remove it first" if wanted else ""
    if (present == spec) if wanted else (present is None):
        return False, ""
    status, messages = ("ok", []) if check else sync_servers((name,), uninstall=not wanted)
    return True, "; ".join(messages) if status == "failed" else ""


def _emit_outcome(outcome: Mapping[str, Any], *, action: str, dry_run: bool, as_json: bool, label_names: Sequence[str] = ()) -> int:
    if outcome["status"] == "failed":
        err_msg = "; ".join(outcome["errors"]) or f"MCP {action} failed"
        if as_json:
            print(json.dumps({"status": "failed", "message": err_msg, "actions": list(outcome["actions"]), "warnings": []}, ensure_ascii=False))
        else:
            print(f"MCP {action} failed: {err_msg}", file=sys.stderr)
        return 1
    actions = list(outcome["actions"])
    if as_json:
        print(json.dumps({"status": outcome["status"], "actions": actions, "warnings": []}, ensure_ascii=False))
        return 0
    if label_names:
        if dry_run:
            if actions:
                prefix = "Would remove" if action == "uninstall" else "Would register"
                names = [a.split()[-1] for a in actions]
                print(f"{prefix} MCP servers: {', '.join(names)}.")
            else:
                print("No managed MCP servers to remove." if action == "uninstall"
                      else f"MCP servers current: {', '.join(label_names)}.")
        else:
            print(f"MCP servers {'removed' if action == 'uninstall' else 'current'}: {', '.join(label_names)}.")
    else:
        print(", ".join(actions) if actions else "MCP servers current.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """`mpclaude-mcp [sync|install|uninstall|list] [--dry-run|--check] [--json]`: reconcile user-scope MCP servers."""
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

    try:
        if args.action == "list":
            items = managed_registry(args.home).inspect()
            if args.json:
                print(json.dumps({
                    "servers": [{"name": i.id, "spec": i.desired_state, "managed": i.id in MANAGED_PURPOSE} for i in items]
                }, ensure_ascii=False, indent=2))
                return 0
            if not items:
                print("No user-scope MCP servers.")
            for item in items:
                where = item.desired_state.get("url") or item.desired_state.get("command") or ""
                owner = "managed" if item.id in MANAGED_PURPOSE else "manual"
                print(f"  {item.id}  [{item.desired_state.get('type', '?')}] {where}  ({owner})")
            return 0

        if declared_json_path:
            raw_declared = json.loads(Path(declared_json_path).read_text(encoding="utf-8"))
            if not isinstance(raw_declared, dict):
                raise ValueError("--declared-json must contain a JSON object.")
            outcome = reconcile_mcp_registry(
                {} if args.action == "uninstall" else raw_declared,
                home=args.home,
                ownership_path=args.ownership_file,
                dry_run=args.dry_run,
            )
            return _emit_outcome(outcome, action=args.action, dry_run=args.dry_run, as_json=args.json)

        outcome = reconcile_mcp_registry(
            MANAGED_SERVERS,
            mode="uninstall" if args.action == "uninstall" else "sync",
            home=args.home,
            managed_names=tuple(MANAGED_SERVERS),
            dry_run=args.dry_run,
        )
        return _emit_outcome(outcome, action=args.action, dry_run=args.dry_run, as_json=args.json,
                             label_names=tuple(MANAGED_SERVERS))
    except (ValueError, OSError, RuntimeError) as exc:
        if args.json:
            print(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": []}, ensure_ascii=False))
        else:
            print(f"mpclaude-mcp: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
