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
        owner="kill-guard", title="Process-kill guard",
        hooks={kill_guard.HOOK_EVENT: _hook(kill_guard.HOOK_MATCHER, kill_guard_command(ctx),
                                            kill_guard.HOOK_TIMEOUT)},
        markers=ctx.markers("kill-guard", kill_guard.HOOK_MARKER, *kill_guard.LEGACY_HOOK_MARKERS),
        permissions=PermissionRules(deny=kill_guard.DENY_RULES),
        labels={"PreToolUse": "Deny dangerous kill selectors"},
        why={"PreToolUse": "Blocks pkill -f, regex/short patterns, options after operands, killall -m, "
                           "kill -1/0 and kill targets fed from broad lookups; native deny rules cover "
                           "the glob-expressible subset when hooks are skipped."},
        risk_off={"PreToolUse": "Broad kill commands run without a guard."},
        confirm_off=True,
    )


def concept_explain_declaration(ctx: SetupContext) -> SettingsDeclaration:
    attest = ctx.workspace_url.rstrip("/") + explain_hook.ATTEST_PATH
    return SettingsDeclaration(
        owner="concept-explain", title="Concept explanation handoff (current turn binding)",
        hooks={explain_hook.EVENT: _hook(explain_hook.MATCHER, ctx.command(EXPLAIN_HOOK_COMMAND, "--hook", attest),
                                         explain_hook.HOOK_TIMEOUT)},
        markers=ctx.markers("concept-explain", attest),
        labels={"PreToolUse": "Mint a current-turn ticket for the handoff tool"},
        why={"PreToolUse": "The hook proves to the host which human turn a handoff call belongs to; the host "
                           "then mints a short-lived single-use ticket. Without it the tool does nothing."},
        risk_off={"PreToolUse": "Concept handoffs are no longer accepted; the original window answers as usual."},
    )


def notify_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.workspace_url.rstrip("/") + "/api/push/notify"
    command = f"curl -sS -m 8 -X POST --data-binary @- {endpoint} >/dev/null 2>&1 || true"
    matchers = {"Notification": "permission_prompt", "PreCompact": ".*", "SessionStart": "compact"}
    return SettingsDeclaration(
        owner="notify", title="Phone push for moments the terminal bell misses",
        hooks={event: _hook(matcher, command, 12.0) for event, matcher in matchers.items()},
        markers=ctx.markers("notify", endpoint),
        labels={"Notification": "Waiting for approval -> push", "PreCompact": "Compaction starting -> record",
                "SessionStart": "Compaction finished -> push"},
        why={"Notification": "Permission prompts fire hooks but write no BEL, and the idle bell is suppressed "
                             "while a dialog is on screen, so approvals are otherwise silent.",
             "PreCompact": "Only PreCompact's trigger distinguishes manual from automatic compaction.",
             "SessionStart": "source=compact marks the moment compaction finished."},
        risk_off={"Notification": "Approvals waiting on screen send no phone notification.",
                  "PreCompact": "The server cannot tell manual from automatic compaction.",
                  "SessionStart": "No push after compaction finishes."},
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
        owner="voice", title="Voice copilot progress and routine approvals", hooks=events,
        markers=ctx.markers("voice", endpoint),
        labels={"Stop": "Turn finished -> announce", "SubagentStop": "Subagent finished -> announce",
                "StopFailure": "Abnormal stop -> announce", "PermissionRequest": "Routine permission -> voice approval",
                "PostToolUse": "Tool finished -> dismiss card"},
        why={"PermissionRequest": "Runs only after the auto-mode bridge answered ask. Without an online voice client "
                                  "the server answers {} immediately and the terminal prompt stays; high-risk "
                                  "requests are never voice-approvable; failures exit 0 with no output."},
        risk_off={"PermissionRequest": "Every permission prompt stays in the local terminal."},
    )


def icloud_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.workspace_url.rstrip("/") + "/api/icloud/hook"
    return SettingsDeclaration(
        owner="icloud", title="Materialize iCloud placeholders on demand",
        hooks={"PreToolUse": _hook(r"^(Read|Grep|Edit|NotebookEdit)$", _curl(endpoint, 45, discard_stdout=False), 50.0)},
        markers=ctx.markers("icloud", endpoint),
        labels={"PreToolUse": "Fetch iCloud placeholders before read/search"},
        why={"PreToolUse": "Processes under a LaunchAgent have dataless materialization off, so reading an evicted "
                           "file fails with EDEADLK; the workspace fetches only the targeted file. The hook never "
                           "emits a permission decision."},
        risk_off={"PreToolUse": "Reading evicted iCloud files fails with EDEADLK until opened manually."},
    )


def auto_mode_bridge_declaration(ctx: SetupContext) -> SettingsDeclaration:
    endpoint = ctx.gateway_url.rstrip("/") + "/api/auto-mode-bridge"
    pre = (f"curl -sS --max-time 45 -X POST {endpoint} -d @- "
           "|| printf '{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"}}'")
    post = f"curl -sS -m 8 -X POST {endpoint} -d @- >/dev/null 2>&1 || true"
    return SettingsDeclaration(
        owner="auto-mode-bridge", title="Command auto-approval (classifier bridge)",
        hooks={"PreToolUse": _hook(".*", pre, 60.0), "PostToolUse": _hook(".*", post, 12.0)},
        markers=ctx.markers("auto-mode-bridge", endpoint),
        values=(ValueRule(("env", "CLAUDE_CODE_AUTO_MODE_SERVER"), "0"),),
        labels={"PreToolUse": "Ask the classifier before each tool call", "PostToolUse": "Record approvals"},
        why={"PreToolUse": "The gateway's classifier judges commands; failures fall back to the native flow.",
             "PostToolUse": "Approval receipts keep the classifier from inferring denials."},
        risk_off={"PreToolUse": "Every command needs manual approval."},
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
