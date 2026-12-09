"""Direct-subscription CLI sessions (claude, codex, agy) bypassing gateway/proxy routing.

This module isolates direct-subscription interactive CLI launches from local gateway
routing (UCP) and workspace hooks so sessions continue working even when the gateway or
workspace service is down.
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .settings import load_settings, render_settings


@dataclass(frozen=True)
class DirectAgentSpec:
    """Static launch specification for one direct-subscription CLI provider."""

    id: str
    binary: str
    window_prefix: str
    supports_claude_resume: bool = False


DIRECT_AGENT_IDS: tuple[str, ...] = ("claude", "codex", "agy")

DIRECT_AGENTS: Mapping[str, DirectAgentSpec] = {
    "claude": DirectAgentSpec(
        id="claude",
        binary="claude",
        window_prefix="direct",
        supports_claude_resume=True,
    ),
    "codex": DirectAgentSpec(
        id="codex",
        binary="codex",
        window_prefix="codex",
        supports_claude_resume=False,
    ),
    "agy": DirectAgentSpec(
        id="agy",
        binary="agy",
        window_prefix="agy",
        supports_claude_resume=False,
    ),
}

_SAFE_SID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}\Z")

_STRIP_ENV_PREFIXES: tuple[str, ...] = (
    "ANTHROPIC_",
    "CLAUDE_CODE_",
)

_STRIP_ENV_EXACT: frozenset[str] = frozenset({
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CLAUDE_JOB_DIR",
    "API_TIMEOUT_MS",
    "API_FORCE_IDLE_TIMEOUT",
    "COLUMNS",
    "LINES",
})

_LOOPBACK_URL_ENV_KEYS: frozenset[str] = frozenset({
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
})

_LOOPBACK_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1",
    "localhost",
    "::1",
    "0.0.0.0",
})

_DIRECT_SETTINGS_TOP_KEYS: tuple[str, ...] = (
    "permissions",
    "effortLevel",
    "theme",
    "enabledPlugins",
    "extraKnownMarketplaces",
    "disableDeepLinkRegistration",
    "enableArtifact",
    "includeCoAuthoredBy",
    "cleanupPeriodDays",
    "autoMode",
    "verbose",
    "worktree",
    "skipWorkflowUsageWarning",
    "preferredNotifChannel",
)

_GATEWAY_SETTINGS_ENV_DROP: frozenset[str] = frozenset({
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_AUTO_MODE_SERVER",
    "CLAUDE_CODE_GATEWAY_HINT_HEADERS",
    "API_FORCE_IDLE_TIMEOUT",
})

_LOCAL_SAFETY_HOOK_MARKERS: tuple[str, ...] = (
    "kill_guard.py",
    "kill_guard_hook.py",
    "mpclaude-kill-guard",
    "canvas-guard",
    "canvas_guard",
    "mpclaude-icloud-hook",
)

_GATEWAY_OR_SERVICE_HOOK_MARKERS: tuple[str, ...] = (
    "127.0.0.1",
    "localhost",
    "auto-mode-bridge",
    "yolonot",
    "explain-hook",
    "explain_hook",
    "/api/",
    "http://",
    "https://",
)

_HOMEBREW_BIN_DIR = Path("/opt/homebrew/bin")

WhichFn = Callable[[str, str | None], str | None]
RunFn = Callable[[Sequence[str], Mapping[str, str], str], int]


def is_direct_agent(agent: str) -> bool:
    """Return True when ``agent`` is a supported direct-subscription provider id."""
    return isinstance(agent, str) and agent in DIRECT_AGENTS


def _is_loopback_url(value: str) -> bool:
    raw = value.strip()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def strip_gateway_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` stripped of gateway routing, Claude parent state, and TTY size vars."""
    cleaned: dict[str, str] = {}
    for key, value in env.items():
        if key in _STRIP_ENV_EXACT:
            continue
        if any(key.startswith(prefix) for prefix in _STRIP_ENV_PREFIXES):
            continue
        if key in _LOOPBACK_URL_ENV_KEYS and _is_loopback_url(value):
            continue
        cleaned[key] = value
    return cleaned


def _is_local_safety_hook_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    if item.get("type") != "command":
        return False
    cmd = item.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    lowered = cmd.lower()
    if any(bad in lowered for bad in _GATEWAY_OR_SERVICE_HOOK_MARKERS):
        return False
    return any(good in lowered for good in _LOCAL_SAFETY_HOOK_MARKERS)


def _filter_direct_hooks(raw_hooks: Any) -> dict[str, list[dict[str, Any]]]:
    """Keep only local pure-Python safety PreToolUse hooks; drop gateway and workspace hooks."""
    if not isinstance(raw_hooks, Mapping):
        return {}
    pre_entries = raw_hooks.get("PreToolUse")
    if not isinstance(pre_entries, list):
        return {}
    kept_groups: list[dict[str, Any]] = []
    for entry in pre_entries:
        if not isinstance(entry, Mapping):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list):
            safe_inner = [copy.deepcopy(dict(item)) for item in inner if _is_local_safety_hook_item(item)]
            if safe_inner:
                group = copy.deepcopy(dict(entry))
                group["hooks"] = safe_inner
                kept_groups.append(group)
        elif _is_local_safety_hook_item(entry):
            kept_groups.append(copy.deepcopy(dict(entry)))
    return {"PreToolUse": kept_groups} if kept_groups else {}


def build_claude_direct_settings(claude_dir: Path) -> dict[str, Any]:
    """Build a gateway-free Claude Code settings dict from ``claude_dir / 'settings.json'``."""
    try:
        src = load_settings(Path(claude_dir) / "settings.json")
    except (OSError, ValueError):
        return {}

    out: dict[str, Any] = {}
    for key in _DIRECT_SETTINGS_TOP_KEYS:
        if key in src:
            out[key] = copy.deepcopy(src[key])

    raw_env = src.get("env")
    if isinstance(raw_env, Mapping):
        filtered_env = {
            k: v
            for k, v in raw_env.items()
            if isinstance(k, str)
            and not k.startswith("ANTHROPIC_")
            and k not in _GATEWAY_SETTINGS_ENV_DROP
        }
        if filtered_env:
            out["env"] = copy.deepcopy(filtered_env)

    filtered_hooks = _filter_direct_hooks(src.get("hooks"))
    if filtered_hooks:
        out["hooks"] = filtered_hooks

    return out


def write_claude_direct_settings_file(
    claude_dir: Path,
    *,
    runtime_root: Path | None = None,
) -> Path:
    """Write filtered direct-Claude settings to a private 0o600 temp JSON file and return its path."""
    target_dir: str | None = None
    if runtime_root is not None:
        root_path = Path(runtime_root)
        root_path.mkdir(parents=True, exist_ok=True)
        target_dir = str(root_path)

    payload = render_settings(build_claude_direct_settings(claude_dir))
    fd, raw_path = tempfile.mkstemp(prefix="cs-direct-claude-", suffix=".json", dir=target_dir)
    path = Path(raw_path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _resolve_binary(
    binary: str,
    path_env: str | None,
    which: WhichFn,
    *,
    homebrew_bin_dir: Path | None = None,
) -> str:
    if which is shutil.which:
        found = shutil.which(binary, path=path_env)
    else:
        try:
            found = which(binary, path=path_env)  # type: ignore[call-arg]
        except TypeError:
            found = which(binary, path_env)
    if found:
        return found
    fallback_dir = _HOMEBREW_BIN_DIR if homebrew_bin_dir is None else homebrew_bin_dir
    fallback = fallback_dir / binary
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError(f"{binary} not found on PATH")


def build_direct_launch(
    agent: str,
    cwd: str,
    *,
    claude_dir: Path,
    env: Mapping[str, str],
    sid: str = "",
    settings_file: Path | None = None,
    which: WhichFn = shutil.which,
) -> tuple[list[str], dict[str, str]]:
    """Build ``(argv, child_env)`` for launching a direct-subscription CLI in ``cwd``."""
    spec = DIRECT_AGENTS.get(agent)
    if spec is None:
        raise ValueError(f"Unknown direct agent: {agent!r}")

    if sid and not _SAFE_SID_RE.fullmatch(sid):
        raise ValueError(f"Invalid session id: {sid!r}")

    child_env = strip_gateway_env(env)
    exe = _resolve_binary(spec.binary, child_env.get("PATH"), which)

    if spec.id == "claude":
        argv = [exe, "--setting-sources", "project,local"]
        if settings_file is not None:
            argv.extend(["--settings", str(settings_file)])
        if sid:
            argv.extend(["--resume", sid])
    else:
        argv = [exe]

    return argv, child_env


def _run_foreground(argv: Sequence[str], env: Mapping[str, str], cwd: str) -> int:
    return subprocess.run(list(argv), env=dict(env), cwd=cwd, check=False).returncode


def run_direct_agent(
    agent: str,
    cwd: str,
    *,
    claude_dir: Path,
    env: Mapping[str, str] | None = None,
    sid: str = "",
    run: RunFn | None = None,
    which: WhichFn = shutil.which,
) -> int:
    """Launch a direct-subscription CLI, managing temporary Claude settings file cleanup."""
    if not is_direct_agent(agent):
        print(f"direct-agent: unknown agent {agent!r}", file=sys.stderr)
        return 2
    if sid and not _SAFE_SID_RE.fullmatch(sid):
        print(f"direct-agent: invalid session id {sid!r}", file=sys.stderr)
        return 2

    source_env = os.environ if env is None else env
    settings_file: Path | None = None
    try:
        if agent == "claude":
            settings_file = write_claude_direct_settings_file(claude_dir)
        argv, child_env = build_direct_launch(
            agent,
            cwd,
            claude_dir=claude_dir,
            env=source_env,
            sid=sid,
            settings_file=settings_file,
            which=which,
        )
        return (run or _run_foreground)(argv, child_env, cwd)
    except FileNotFoundError as exc:
        print(f"direct-agent: {exc}", file=sys.stderr)
        return 127
    except ValueError as exc:
        print(f"direct-agent: {exc}", file=sys.stderr)
        return 2
    finally:
        if settings_file is not None:
            try:
                settings_file.unlink(missing_ok=True)
            except OSError:
                pass
