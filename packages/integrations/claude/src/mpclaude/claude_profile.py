"""Declared Claude Code settings: hooks, environment opt-outs, permission rules and external fragments.

Every entry here is data for :class:`mpclaude.settings.SettingsReconciler`; nothing in this
module writes files. Hook commands point at absolute console-script paths resolved at
install time, and loopback service URLs come from :class:`SetupContext`. External tools
contribute their own settings declarations via declarative JSON/TOML fragments without
requiring ``mpclaude`` to import any external package.
"""

from __future__ import annotations

import json
import shlex
import shutil
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import explain_hook, kill_guard
from .settings import (
    PermissionRules,
    SettingsDeclaration,
    ValueRule,
    falsy_string,
    integer_at_least,
    truthy_string,
)

DEFAULT_WORKSPACE_URL = "http://127.0.0.1:8850"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:9223"
REQUEST_TIMEOUT_MS = 1200000
REQUEST_TIMEOUT_CEILING_MS = 1800000

DEFAULT_BIN_DIR = Path.home() / ".local" / "bin"
DEFAULT_SYSTEM_PYTHON = "/usr/bin/python3"
KILL_GUARD_COMMAND = "mpclaude-kill-guard"
EXPLAIN_HOOK_COMMAND = "mpclaude-explain-hook"

_FRAGMENT_SUFFIXES = (".json", ".toml")
_FRAGMENT_ACCEPTS: dict[str, Callable[[Any], bool]] = {
    "truthy_string": truthy_string,
    "falsy_string": falsy_string,
}


@dataclass(frozen=True)
class SetupContext:
    """Install-time inputs: where console scripts live, loopback URLs, and external fragments."""

    bin_dir: Path
    workspace_url: str = DEFAULT_WORKSPACE_URL
    gateway_url: str = DEFAULT_GATEWAY_URL
    request_timeout_ms: int = REQUEST_TIMEOUT_MS
    extra_markers: dict[str, tuple[str, ...]] = field(default_factory=dict)
    external_fragments: tuple[Mapping[str, Any], ...] = ()
    fragment_dirs: tuple[Path, ...] = ()
    kill_guard_python: str = DEFAULT_SYSTEM_PYTHON
    kill_guard_script: Path | None = None

    def __post_init__(self) -> None:
        if not Path(self.bin_dir).is_absolute():
            raise ValueError("bin_dir must be an absolute path.")
        if not 0 < self.request_timeout_ms <= REQUEST_TIMEOUT_CEILING_MS:
            raise ValueError(f"request_timeout_ms must be within 1..{REQUEST_TIMEOUT_CEILING_MS}.")
        if not isinstance(self.kill_guard_python, str) or not self.kill_guard_python.strip():
            raise ValueError("kill_guard_python must be a nonempty executable path.")
        if self.kill_guard_script is not None:
            script = Path(self.kill_guard_script)
            if not script.is_absolute():
                raise ValueError("kill_guard_script must be an absolute path.")
            object.__setattr__(self, "kill_guard_script", script)
        object.__setattr__(self, "external_fragments", tuple(self.external_fragments))
        object.__setattr__(self, "fragment_dirs", tuple(Path(p) for p in self.fragment_dirs))

    def command(self, name: str, *args: str) -> str:
        return " ".join(shlex.quote(part) for part in (str(Path(self.bin_dir) / name), *args))

    def markers(self, owner: str, *base: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*base, *self.extra_markers.get(owner, ()))))


def _hook(matcher: str | None, command: str, timeout: float) -> dict[str, object]:
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": timeout}]}


def _curl(endpoint: str, seconds: int, *, discard_stdout: bool, fail: bool = True) -> str:
    flags = "-fsS" if fail else "-sS"
    sink = " >/dev/null 2>&1" if discard_stdout else " 2>/dev/null"
    return f"curl {flags} -m {seconds} -X POST --data-binary @- {endpoint}{sink} || true"


def kill_guard_script_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the version-stable staged path for ``kill_guard.py`` outside any rolling uv CPython tree."""
    from mpcore.paths import plugin_state_dir

    return (
        plugin_state_dir("claude", env=env, override_envs=("MPCLAUDE_STATE_DIR",))
        / "hooks"
        / "kill_guard.py"
    ).absolute()


def stage_kill_guard_hook(
    dest_dir: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    check: bool = False,
) -> tuple[Path, bool]:
    """Stage ``kill_guard.py`` and ``shell_lexer.py`` into ``{state_dir}/claude/hooks/``; return (script_path, changed)."""
    from mpcore.fs import write_file_locked

    src_dir = Path(kill_guard.__file__).resolve().parent
    target_dir = Path(dest_dir).expanduser().absolute() if dest_dir is not None else kill_guard_script_path(env=env).parent
    changed = False
    for name in ("kill_guard.py", "shell_lexer.py"):
        src = src_dir / name
        dst = target_dir / name
        want = src.read_bytes()
        try:
            current = dst.read_bytes() if dst.is_file() and not dst.is_symlink() else None
        except OSError:
            current = None
        if current == want:
            continue
        changed = True
        if not check:
            if dst.is_symlink():
                dst.unlink()
            write_file_locked(dst, want, mode="atomic", file_mode=0o644)
    return target_dir / "kill_guard.py", changed


def kill_guard_command(ctx: SetupContext) -> str:
    """Build the system-Python PreToolUse command for ``kill_guard.py`` (decoupled from uv Python)."""
    script = ctx.kill_guard_script if ctx.kill_guard_script is not None else kill_guard_script_path()
    return " ".join(shlex.quote(part) for part in (ctx.kill_guard_python, "-I", "-B", str(script)))


def kill_guard_declaration(ctx: SetupContext) -> SettingsDeclaration:
    return SettingsDeclaration(
        owner="kill-guard", title="杀进程守卫",
        hooks={kill_guard.HOOK_EVENT: _hook(kill_guard.HOOK_MATCHER, kill_guard_command(ctx),
                                            kill_guard.HOOK_TIMEOUT)},
        markers=ctx.markers("kill-guard", kill_guard.HOOK_MARKER, *kill_guard.LEGACY_HOOK_MARKERS),
        permissions=PermissionRules(deny=kill_guard.DENY_RULES),
        labels={"PreToolUse": "拦截危险通配杀进程"},
        why={"PreToolUse": "拦截 pkill -f、正则/过短模式、参数顺序颠倒、killall -m、kill -1/0 及宽泛检索喂给 "
                           "kill 的命令；原生 deny 规则覆盖可用通配表达的子集以防跳过钩子。"},
        risk_off={"PreToolUse": "带危险通配的杀进程命令不再受守卫拦截。"},
        confirm_off=True,
    )


def concept_explain_declaration(ctx: SetupContext) -> SettingsDeclaration:
    attest = ctx.workspace_url.rstrip("/") + explain_hook.ATTEST_PATH
    return SettingsDeclaration(
        owner="concept-explain", title="概念讲解候选（当前轮绑定）",
        hooks={explain_hook.EVENT: _hook(explain_hook.MATCHER, ctx.command(EXPLAIN_HOOK_COMMAND, "--hook", attest),
                                         explain_hook.HOOK_TIMEOUT)},
        markers=ctx.markers("concept-explain", attest),
        labels={"PreToolUse": "为讲解候选签发当前轮凭据"},
        why={"PreToolUse": "讲解候选工具被调用时，钩子向宿主证明这一次调用属于哪一轮人类输入，宿主据此签发"
                           "一张短期单次凭据；没有这张凭据，候选工具什么也不做。"},
        risk_off={"PreToolUse": "概念讲解候选不再受理，原窗口照常回答；其它工具调用与权限流程不受影响。"},
    )


def notify_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.workspace_url.rstrip("/") + "/api/push/notify"
    command = f"curl -sS -m 8 -X POST --data-binary @- {endpoint} >/dev/null 2>&1 || true"
    matchers = {"Notification": "permission_prompt", "PreCompact": ".*", "SessionStart": "compact"}
    return SettingsDeclaration(
        owner="notify", title="推送到手机（响铃覆盖不到的场景）",
        hooks={event: _hook(matcher, command, 12.0) for event, matcher in matchers.items()},
        markers=ctx.markers("notify", endpoint),
        labels={"Notification": "等待批准 → 推送", "PreCompact": "即将压缩 → 记录",
                "SessionStart": "压缩完成 → 推送"},
        why={"Notification": "权限提示经由 gC() 发出，该出口只触发钩子、不写入 BEL；而常规空闲响铃的"
                             "判断条件包含 !isDialogOnScreen()，权限提示框本身就是该 dialog。两条路径都不响铃。",
             "PreCompact": "自动压缩不推送（Claude 会自行继续工作）；只有 PreCompact 的 trigger 能区分"
                           "手动与自动压缩，因此需要两个钩子配合。",
             "SessionStart": "source=compact 才对应「压缩完成」的时刻。实测 4 次压缩中，有 2 次"
                             "在三分钟内没有任何推送。"},
        risk_off={"Notification": "等待批准时手机不会收到任何通知，只能在屏幕上看到。",
                  "PreCompact": "服务端无法区分手动与自动压缩，「压缩完成」通知也将不再推送。",
                  "SessionStart": "压缩完成后不再推送（其他推送不受影响）。"},
    )


def voice_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.workspace_url.rstrip("/") + "/api/voice/hook"
    stop = _curl(endpoint, 10, discard_stdout=False)
    events = {
        "Stop": _hook(".*", stop, 12.0),
        "SubagentStop": _hook(".*", stop, 12.0),
        "StopFailure": _hook(".*", stop, 12.0),
        "PermissionRequest": _hook(".*", _curl(endpoint, 118, discard_stdout=False), 120.0),
        "PostToolUse": _hook(".*", _curl(endpoint, 3, discard_stdout=True), 5.0),
    }
    return SettingsDeclaration(
        owner="voice", title="语音副驾动向与常规审批", hooks=events,
        markers=ctx.markers("voice", endpoint),
        labels={"Stop": "主回合结束 → 语音播报", "SubagentStop": "子代理结束 → 语音播报",
                "StopFailure": "异常停止 → 语音播报", "PermissionRequest": "常规权限请求 → 语音审批",
                "PostToolUse": "工具执行完成 → 静默消卡"},
        why={"Stop": "主会话回合结束时把停顿动向发给工作台 /api/voice/hook，由语音副驾播报结果或等待下一步指令。",
             "SubagentStop": "后台或并行子代理结束时把结果摘要发给语音副驾，便于离开屏幕时及时得知阶段进展。",
             "StopFailure": "会话因错误或中断异常停止时及时通知语音副驾，避免误以为仍在后台执行。",
             "PermissionRequest": "与 auto-mode-bridge（yolonot）零冲突：只在 yolonot 判 ask 进入权限确认时接手常规审批。"
                                  "无语音客户端在线时服务端在 <5ms 内返回 {} 保留终端弹窗；高危（Tier 2）请求在代码级禁止语音批准，"
                                  "立即返回 {} 留回 Mac 终端；服务未启动或超时时静默退出 0 且无 stdout，绝不默认放行。",
             "PostToolUse": "工具已在终端或语音端放行并执行完毕后，只做静默消卡（丢弃 stdout、不输出任何决策），"
                            "收起过时的语音审批卡片，与 auto-mode-bridge 的 PostToolUse 批准回执零冲突。"},
        risk_off={"Stop": "主会话回合结束时语音副驾不再收到动向播报，不影响 Claude Code 正常运行。",
                  "SubagentStop": "子代理完成时语音副驾不再播报进展，不影响子代理结果回传主会话。",
                  "StopFailure": "会话异常停止时语音副驾不再播报故障，需要回到终端查看。",
                  "PermissionRequest": "所有需要确认的权限请求都只留在本地终端弹窗，无法通过语音副驾审批；安全性不会降低。",
                  "PostToolUse": "在终端手动批准后，语音副驾上对应的待审批卡片不会自动收起，但不影响命令执行与 auto-mode-bridge 记账。"},
    )


def icloud_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.workspace_url.rstrip("/") + "/api/icloud/hook"
    return SettingsDeclaration(
        owner="icloud", title="按需拉取 iCloud 占位符",
        hooks={"PreToolUse": _hook(r"^(Read|Grep|Edit|NotebookEdit)$", _curl(endpoint, 45, discard_stdout=False), 50.0)},
        markers=ctx.markers("icloud", endpoint),
        labels={"PreToolUse": "读/搜前自动拉取 iCloud 占位符"},
        why={"PreToolUse": "tmux 与 Claude Code 跑在 LaunchAgent 进程树下，系统默认关闭 VFS 占位符自动下载，"
                           "直接 Read/Grep 被 iCloud 逐出的文件会报 EDEADLK (os error 11)。"
                           "钩子只通过工作台下载线程按需拉取本次目标文件（目录搜索有数量与体积上限），"
                           "不开启进程级 ON，避免全盘扫描撑爆磁盘，也不参与权限放行决策。"},
        risk_off={"PreToolUse": "Claude 读取或搜索 iCloud 云端占位符文件时会直接报 EDEADLK / os error 11，"
                                "需先手动在访达或工作台文件树中点开下载；本地文件不受影响。"},
    )


def auto_mode_bridge_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.gateway_url.rstrip("/") + "/api/auto-mode-bridge"
    pre = (f"curl -sS --max-time 45 -X POST {endpoint} -d @- "
           "|| printf '{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"}}'")
    post = f"curl -sS -m 8 -X POST {endpoint} -d @- >/dev/null 2>&1 || true"
    return SettingsDeclaration(
        owner="auto-mode-bridge", title="命令自动批准（分类器）",
        hooks={"PreToolUse": _hook(".*", pre, 60.0), "PostToolUse": _hook(".*", post, 12.0)},
        markers=ctx.markers("auto-mode-bridge", endpoint),
        values=(ValueRule(("env", "CLAUDE_CODE_AUTO_MODE_SERVER"), "0"),),
        labels={"PreToolUse": "判定是否允许", "PostToolUse": "记录用户批准（批准回执）"},
        why={"PreToolUse": "每次工具调用前先询问容器中的 yolonot；它判定输入中带 command 的工具"
                           "（如 Bash、Monitor），其他工具直接返回空结果，由 Claude 原生权限处理。",
             "PostToolUse": "命令执行完成后才发送，yolonot 用它记录「用户已批准」（hook.go:339-354 "
                            "saveApproved）。它与「判定是否允许」覆盖同一批工具；缺少任何一个，"
                            "该工具已批准过的命令在下次重试时会被视为用户曾拒绝。"},
        risk_off={"PreToolUse": "恢复为 Claude 原生权限提示，每条命令都需要手动确认（安全性不会降低）。",
                  "PostToolUse": "🔴 会重新引入硬拒绝缺陷：yolonot 收不到批准回执，hook.go:460 会把"
                                 "「重试同一条命令」推断为用户曾拒绝，进而硬拒绝已批准过的命令。"
                                 "实测 13 天：20 条 session_deny，19 条误记的 human/deny。"},
        confirm_off=True,
    )


def _env(owner: str, title: str, *rules: ValueRule) -> SettingsDeclaration:
    return SettingsDeclaration(owner=owner, title=title, values=rules)


def env_optout_declarations(ctx: SetupContext) -> list[SettingsDeclaration]:
    timeout = str(ctx.request_timeout_ms)
    return [
        _env("autoupdater", "Homebrew owns Claude Code upgrades",
             ValueRule(("env", "DISABLE_AUTOUPDATER"), "1", truthy_string)),
        _env("deeplink", "No claude-cli:// link handler registration",
             ValueRule(("disableDeepLinkRegistration",), "disable")),
        _env("feedback-optout", "No feedback surveys, drafts or error reports",
             ValueRule(("env", "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY"), "1", truthy_string),
             ValueRule(("env", "DISABLE_ERROR_REPORTING"), "1", truthy_string),
             ValueRule(("feedbackDrafts",), "off")),
        _env("artifact-optout", "Artifact tool disabled",
             ValueRule(("env", "CLAUDE_CODE_DISABLE_ARTIFACT"), "1", truthy_string),
             ValueRule(("enableArtifact",), False)),
        _env("bg-isolation", "Background sessions edit their project in place",
             ValueRule(("worktree", "bgIsolation"), "none")),
        _env("request-timeout", "Client request and stream idle timeouts",
             ValueRule(("env", "API_TIMEOUT_MS"), timeout, integer_at_least(ctx.request_timeout_ms), False),
             ValueRule(("env", "CLAUDE_STREAM_IDLE_TIMEOUT_MS"), timeout, integer_at_least(ctx.request_timeout_ms), False),
             ValueRule(("env", "API_FORCE_IDLE_TIMEOUT"), "false", falsy_string, False)),
        _env("gateway-hints", "Per-request class hint headers for the gateway",
             ValueRule(("env", "CLAUDE_CODE_GATEWAY_HINT_HEADERS"), "1")),
        _env("subagent-routing", "Subagents use the gateway's parent-capped subagent route",
             ValueRule(("env", "CLAUDE_CODE_SUBAGENT_MODEL"), "subagent")),
    ]


def _resolve_hook_command(entry: Mapping[str, Any], ctx: SetupContext) -> str:
    raw = entry.get("command")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Fragment hook entry must specify a nonempty 'command' string.")
    args = entry.get("args", ())
    if not isinstance(args, (list, tuple)) or any(not isinstance(a, str) for a in args):
        raise ValueError("Fragment hook 'args' must be a list of strings.")
    if Path(raw).is_absolute() or " " in raw:
        if args:
            return " ".join((raw, *(shlex.quote(a) for a in args)))
        return raw
    return ctx.command(raw, *args)


def _fragment_hook(event: str, spec: Any, ctx: SetupContext) -> dict[str, object]:
    if not isinstance(spec, Mapping):
        raise ValueError(f"Fragment hook for {event!r} must be a mapping.")
    if "hooks" in spec and isinstance(spec["hooks"], list):
        matcher = spec.get("matcher")
        if matcher is not None and not isinstance(matcher, str):
            raise ValueError(f"Fragment hook matcher for {event!r} must be a string or null.")
        normalized = []
        for item in spec["hooks"]:
            if not isinstance(item, Mapping):
                raise ValueError(f"Fragment hook command item for {event!r} must be a mapping.")
            cmd = _resolve_hook_command(item, ctx)
            timeout = float(item.get("timeout", 10.0))
            normalized.append({"type": str(item.get("type", "command")), "command": cmd, "timeout": timeout})
        return {"matcher": matcher, "hooks": normalized}
    matcher = spec.get("matcher")
    if matcher is not None and not isinstance(matcher, str):
        raise ValueError(f"Fragment hook matcher for {event!r} must be a string or null.")
    cmd = _resolve_hook_command(spec, ctx)
    timeout = float(spec.get("timeout", 10.0))
    return _hook(matcher, cmd, timeout)


def _fragment_values(raw_values: Any) -> tuple[ValueRule, ...]:
    if raw_values is None:
        return ()
    if not isinstance(raw_values, (list, tuple)):
        raise ValueError("Fragment 'values' must be a list.")
    rules: list[ValueRule] = []
    for item in raw_values:
        if not isinstance(item, Mapping):
            raise ValueError("Each fragment value rule must be a mapping.")
        path = item.get("path")
        if isinstance(path, str):
            parts = tuple(p for p in path.split(".") if p)
        elif isinstance(path, (list, tuple)) and all(isinstance(p, str) and p for p in path):
            parts = tuple(path)
        else:
            raise ValueError("Fragment value rule 'path' must be a non-empty list of strings.")
        if not parts:
            raise ValueError("Fragment value rule 'path' cannot be empty.")
        if "want" not in item:
            raise ValueError("Fragment value rule requires 'want'.")
        accepts_name = item.get("accepts")
        accepts: Callable[[Any], bool] | None = None
        if accepts_name is not None:
            if accepts_name not in _FRAGMENT_ACCEPTS:
                raise ValueError(f"Unsupported fragment accepts predicate: {accepts_name!r}")
            accepts = _FRAGMENT_ACCEPTS[accepts_name]
        remove_on_uninstall = bool(item.get("remove_on_uninstall", True))
        rules.append(ValueRule(parts, item["want"], accepts, remove_on_uninstall))
    return tuple(rules)


def declaration_from_fragment(data: Mapping[str, Any], ctx: SetupContext) -> SettingsDeclaration:
    """Convert a declarative external JSON/TOML settings fragment mapping into a SettingsDeclaration."""
    if not isinstance(data, Mapping):
        raise ValueError("Settings fragment must be a mapping.")
    owner = data.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("Settings fragment requires a nonempty string 'owner'.")
    title = str(data.get("title") or "")
    raw_hooks = data.get("hooks") or {}
    if not isinstance(raw_hooks, Mapping):
        raise ValueError("Settings fragment 'hooks' must be a mapping.")
    hooks = {str(event): _fragment_hook(str(event), spec, ctx) for event, spec in raw_hooks.items()}

    raw_markers = data.get("markers") or ()
    if not isinstance(raw_markers, (list, tuple)) or any(not isinstance(m, str) or not m for m in raw_markers):
        raise ValueError("Settings fragment 'markers' must be a list of nonempty strings.")
    markers = ctx.markers(owner, *raw_markers) if (raw_markers or owner in ctx.extra_markers) else ()

    raw_perms = data.get("permissions") or {}
    if not isinstance(raw_perms, Mapping):
        raise ValueError("Settings fragment 'permissions' must be a mapping.")
    perm_lists: dict[str, tuple[str, ...]] = {}
    for key in ("allow", "ask", "deny"):
        vals = raw_perms.get(key) or ()
        if not isinstance(vals, (list, tuple)) or any(not isinstance(r, str) for r in vals):
            raise ValueError(f"Settings fragment 'permissions.{key}' must be a list of strings.")
        perm_lists[key] = tuple(vals)

    values = _fragment_values(data.get("values"))

    def _str_map(field_name: str) -> dict[str, str]:
        raw = data.get(field_name) or {}
        if not isinstance(raw, Mapping):
            raise ValueError(f"Settings fragment {field_name!r} must be a mapping.")
        return {str(k): str(v) for k, v in raw.items()}

    return SettingsDeclaration(
        owner=owner,
        title=title,
        hooks=hooks,
        markers=markers,
        values=values,
        permissions=PermissionRules(**perm_lists),
        labels=_str_map("labels"),
        why=_str_map("why"),
        risk_off=_str_map("risk_off"),
        confirm_off=bool(data.get("confirm_off", False)),
    )


def load_fragment_file(path: Path) -> dict[str, Any]:
    """Load one declarative settings fragment from a ``.json`` or ``.toml`` file."""
    target = Path(path)
    suffix = target.suffix.lower()
    raw = target.read_bytes()
    if suffix == ".json":
        parsed = json.loads(raw.decode("utf-8"))
    elif suffix == ".toml":
        parsed = tomllib.loads(raw.decode("utf-8"))
    else:
        raise ValueError(f"Unsupported fragment file suffix {suffix!r}; expected .json or .toml.")
    if not isinstance(parsed, dict):
        raise ValueError(f"Fragment file {target} must contain an object/table.")
    return parsed


def load_fragments_from_dirs(dirs: Sequence[Path]) -> list[dict[str, Any]]:
    """Load every ``*.json`` / ``*.toml`` settings fragment from ``dirs`` in deterministic sorted order."""
    out: list[dict[str, Any]] = []
    for directory in dirs:
        base = Path(directory)
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_file() and entry.suffix.lower() in _FRAGMENT_SUFFIXES:
                out.append(load_fragment_file(entry))
    return out


DeclarationFactory = Callable[[SetupContext], SettingsDeclaration]

HOOK_FACTORIES: dict[str, DeclarationFactory] = {
    "kill-guard": kill_guard_declaration,
    "concept-explain": concept_explain_declaration,
    "notify": notify_declaration,
    "voice": voice_declaration,
    "icloud": icloud_declaration,
    "auto-mode-bridge": auto_mode_bridge_declaration,
}


def _external_declarations(ctx: SetupContext) -> dict[str, SettingsDeclaration]:
    raw_fragments: list[Mapping[str, Any]] = [*load_fragments_from_dirs(ctx.fragment_dirs), *ctx.external_fragments]
    decls: dict[str, SettingsDeclaration] = {}
    builtin = set(HOOK_FACTORIES) | {decl.owner for decl in env_optout_declarations(ctx)}
    for raw in raw_fragments:
        decl = declaration_from_fragment(raw, ctx)
        if decl.owner in builtin or decl.owner in decls:
            raise ValueError(f"Duplicate settings fragment owner: {decl.owner!r}")
        decls[decl.owner] = decl
    return decls


def owner_names(ctx: SetupContext) -> tuple[str, ...]:
    """All declaration owners in install order (built-in hooks, external fragments, env opt-outs)."""
    ext = _external_declarations(ctx)
    return (*HOOK_FACTORIES, *ext, *(decl.owner for decl in env_optout_declarations(ctx)))


def declarations(ctx: SetupContext, *, only: Sequence[str] = (), skip: Sequence[str] = ()) -> list[SettingsDeclaration]:
    """Managed declarations in install order, filtered by owner name before any built-in factory runs."""
    ext = _external_declarations(ctx)
    env = {decl.owner: decl for decl in env_optout_declarations(ctx)}
    known = (*HOOK_FACTORIES, *ext, *env)
    unknown = (set(only) | set(skip)) - set(known)
    if unknown:
        raise ValueError("Unknown settings owners: " + ", ".join(sorted(unknown)))
    wanted = [owner for owner in known if (not only or owner in only) and owner not in skip]
    out: list[SettingsDeclaration] = []
    for owner in wanted:
        if owner in HOOK_FACTORIES:
            out.append(HOOK_FACTORIES[owner](ctx))
        elif owner in ext:
            out.append(ext[owner])
        else:
            out.append(env[owner])
    return out


def default_bin_dir() -> Path:
    """Directory of the installed hook console scripts on PATH, defaulting to ``~/.local/bin``."""
    found = shutil.which(KILL_GUARD_COMMAND)
    return Path(found).absolute().parent if found else (Path.home() / ".local" / "bin")


def managed_declarations(
    *,
    external_fragments: Sequence[Mapping[str, Any]] = (),
    fragment_dirs: Sequence[Path] = (),
) -> list[SettingsDeclaration]:
    """Zero-argument entry point: every managed declaration with default install-time inputs."""
    return declarations(SetupContext(bin_dir=default_bin_dir(), external_fragments=tuple(external_fragments),
                                     fragment_dirs=tuple(fragment_dirs)))
