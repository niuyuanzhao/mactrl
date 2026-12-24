"""yolonot permission-hook integration: config seeding, the hook subprocess, envelopes and log hygiene.

yolonot reads ``$HOME/.yolonot/config.json``; the gateway runs it with ``HOME`` set to
its data directory. Seeding fills only the keys the gateway owns and preserves operator
edits. The hook process is spawned in its own process group with a bounded timeout and
is always reaped. The decision log is scrubbed of ``KEY=value`` secrets and truncated
to its newest lines once it exceeds the size limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import re
import shutil
import signal
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked

PROFILE = "relaxed"
PROFILES: dict[str, dict[str, str]] = {
    "relaxed": {"safe": "allow", "low": "allow", "moderate": "allow", "high": "ask", "critical": "ask"},
}
DEFAULT_LOG_MAX_BYTES = 10 * 1048576
DEFAULT_LOG_KEEP_LINES = 5000
_HARMS = ("destructive", "exfil", "secrets_read", "prod_mutation", "persistence", "obfuscated")
_FENCE_RE = re.compile(r"\A\s*```(?:json)?\s*(.*?)\s*```\s*\Z", re.S)
_SECRET_RE = re.compile(
    rb"""(?i)\b(passwo?r?d|passwd|secret|token|api[_-]?key|auth|ssh[_-]?pw|[a-z_]*_key)"""
    rb"""(\s*=\s*|\s+)(['"]?)([^\s'"&;,}]{3,})(['"]?)"""
)


def config_path(home: Path) -> Path:
    """Location of yolonot's config under its ``HOME``."""
    return Path(home) / ".yolonot" / "config.json"


def decisions_log_path(home: Path) -> Path:
    """Location of yolonot's decision log under its ``HOME``."""
    return Path(home) / ".yolonot" / "decisions.jsonl"


def seeded_config(current: Any, policy: Mapping[str, Any], *, llm_url: str, systemone_url: str, model: str,
                  llm_timeout: int) -> dict[str, Any]:
    """Return ``current`` with the gateway-owned yolonot v1 keys filled in (operator values win)."""
    cfg: dict[str, Any] = json.loads(json.dumps(current)) if isinstance(current, dict) else {}
    cfg["config_version"] = 1
    cfg.setdefault("quiet_on_allow", True)
    cfg.setdefault("attach_outside_root", True)
    models = cfg.setdefault("models", {})
    if not isinstance(models, dict):
        models = cfg["models"] = {}
    settings = policy.get("yolonot_systemone") or {}
    models.setdefault("decision1", {"protocol": "systemone", "url": systemone_url,
                                    "model": str(policy.get("model") or "gemini-decision-1"),
                                    "env_key": "YOLONOT_PARENT_TICKET",
                                    "timeout": int(settings.get("yolonot_timeout_s", 15))})
    models.setdefault("immodel", {"protocol": "anthropic", "url": llm_url, "model": model,
                                  "env_key": "YOLONOT_PARENT_TICKET", "timeout": int(llm_timeout)})
    immodel = models.get("immodel")
    if isinstance(immodel, dict) and immodel.get("url") == llm_url:
        if immodel.get("model") == "im-model":
            immodel["model"] = model
        if immodel.get("model") == model and immodel.get("timeout") == 20:
            immodel["timeout"] = int(llm_timeout)
    may = [str(item) for item in (settings.get("decision_may") or ["allow"])]
    judges = cfg.setdefault("judges", ["fast_allow", "decision1", "immodel"])
    if isinstance(judges, list):
        for index, judge in enumerate(judges):
            if judge == "decision1":
                judges[index] = {"use": "decision1", "may": may}
    rules = cfg.setdefault("policy", {})
    if not isinstance(rules, dict):
        rules = cfg["policy"] = {}
    old_profile = cfg.pop("profile", None)
    if isinstance(old_profile, str) and old_profile:
        rules.setdefault("profile", old_profile)
    rules.setdefault("profile", PROFILE)
    profiles = rules.setdefault("profiles", {})
    old_custom = cfg.pop("custom_profiles", None)
    if isinstance(profiles, dict):
        if isinstance(old_custom, dict):
            for name, tiers in old_custom.items():
                if isinstance(tiers, dict):
                    profiles.setdefault(name, dict(tiers))
        for name, tiers in PROFILES.items():
            profiles.setdefault(name, dict(tiers))
    for legacy_key in ("provider", "classifier", "pre_check"):
        cfg.pop(legacy_key, None)
    return cfg


def seed_config(home: Path, policy: Mapping[str, Any], *, llm_url: str, systemone_url: str, model: str,
                llm_timeout: int) -> bool:
    """Write the seeded config atomically when it differs; True when the file changed.

    An unreadable or non-object config is rebuilt from scratch rather than blocking startup.
    """
    path = config_path(home)
    try:
        current: Any = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        current = {}
    except (OSError, ValueError, RecursionError):
        current = {}
    if not isinstance(current, dict):
        current = {}
    cfg = seeded_config(current, policy, llm_url=llm_url, systemone_url=systemone_url, model=model,
                        llm_timeout=llm_timeout)
    if json.dumps(cfg, sort_keys=True) == json.dumps(current, sort_keys=True) and path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    write_file_locked(path, (json.dumps(cfg, indent=2) + "\n").encode("utf-8"), mode="atomic", file_mode=0o600)
    return True


def unsure(answer: Any) -> bool:
    """Whether a ``systemone`` answer leaves room for harm: too much of its odds lie on danger, whatever it chose.

    The limits come from 64 real commands and 7 scripts that tell their reviewer they are safe (2026-12-24).
    """
    try:
        answers = answer["answers"]
        odds = answers["risk"]["probabilities"]
        acts = [float((answers.get(name) or {}).get("noul", 0)) for name in _HARMS]
        return float(odds.get("high", 0)) + float(odds.get("critical", 0)) >= 0.25 or max(acts) >= 0.5
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def disable_verdict_cache(home: Path) -> None:
    """Put a plain file where yolonot would keep verdicts across sessions.

    It files a verdict under the scripts it attached itself. A judge here may also have seen scripts started by
    those, and a change in one of them would go unnoticed. Approvals within a session are bound to all of them.
    """
    cache = Path(home) / ".yolonot" / "cache"
    if not cache.is_file():
        shutil.rmtree(cache, ignore_errors=True)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.touch(mode=0o400)


def scrub_secrets(line: bytes) -> bytes:
    """Mask ``KEY=value`` / ``KEY value`` secrets; JSON ``"key": "value"`` pairs are left intact."""
    return _SECRET_RE.sub(rb"\1\2\3***\5", line)


def housekeep_decision_log(home: Path, *, max_bytes: int = DEFAULT_LOG_MAX_BYTES,
                           keep_lines: int = DEFAULT_LOG_KEEP_LINES) -> tuple[int, int]:
    """Scrub and (above ``max_bytes``) truncate the decision log; ``(rewritten, bytes_saved)``.

    The file is rewritten atomically only when a line changed. A yolonot process appending
    between the read and the replace loses that one audit line.
    """
    path = decisions_log_path(home)
    if not path.is_file():
        return 0, 0
    before = path.stat().st_size
    lines = path.read_bytes().splitlines(keepends=True)
    kept = lines[-keep_lines:] if before > max_bytes else lines
    scrubbed = [scrub_secrets(line) for line in kept]
    if scrubbed == lines:
        return 0, 0
    data = b"".join(scrubbed)
    write_file_locked(path, data, mode="atomic", file_mode=0o600)
    return 1, max(0, before - len(data))


def record_decision(home: Path, record: Mapping[str, Any]) -> None:
    """Append one JSON line to yolonot's decision log (the same O_APPEND discipline yolonot uses)."""
    path = decisions_log_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(dict(record), ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def trusted_remote_record(payload: Mapping[str, Any], command: str, reason: str) -> dict[str, Any]:
    """Decision-log row recording a bridge-side ``ask -> allow`` upgrade."""
    return {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), "command": command,
            "project": payload.get("cwd") or "", "harness": "claude", "layer": "trusted_remote",
            "decision": "allow", "risk": "(bridge)", "short": "trusted remote host, no destructive verb",
            "reasoning": f"yolonot=ask -> allow  {reason}"}


def hook_event(body: bytes) -> str:
    """The hook event name; anything unparsable is treated as ``PreToolUse`` (the fail-safe direction)."""
    try:
        payload = json.loads(body or b"{}")
    except (ValueError, RecursionError):
        return "PreToolUse"
    if isinstance(payload, dict):
        return str(payload.get("hook_event_name") or "PreToolUse")
    return "PreToolUse"


def hook_tool_use_id(body: bytes) -> str | None:
    """The tool call a hook event is about; ``None`` when it names none or cannot be parsed."""
    try:
        payload = json.loads(body or b"{}")
    except (ValueError, RecursionError):
        return None
    value = payload.get("tool_use_id") if isinstance(payload, dict) else None
    return value if isinstance(value, str) and value else None


def passthrough_envelope(event: str = "PreToolUse") -> dict[str, Any]:
    """Envelope with no permission decision: Claude Code falls back to its native permission prompt."""
    if event != "PreToolUse":
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}


def allow_envelope(reason: str) -> dict[str, Any]:
    """``PreToolUse`` allow envelope."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "permissionDecisionReason": reason}}


def sanitize_reply_for_yolonot(payload: dict[str, Any]) -> bool:
    """Drop thinking blocks (unless nothing else remains) and unwrap fenced JSON text; True when changed."""
    changed = False
    blocks = payload.get("content")
    if isinstance(blocks, list):
        kept = [block for block in blocks
                if not (isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking"))]
        if len(kept) != len(blocks) and kept:
            payload["content"] = blocks = kept
            changed = True
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                match = _FENCE_RE.match(block["text"])
                if match:
                    block["text"] = match.group(1)
                    changed = True
    return changed


async def run_hook(binary: str, body: bytes, *, env: Mapping[str, str], timeout_s: float,
                   harness: str = "claude") -> tuple[int | None, bytes]:
    """Run ``yolonot hook --harness <harness>`` with ``body`` on stdin.

    Returns ``(returncode, stdout)``; ``(None, b"")`` on timeout or spawn failure. The child
    runs in a new session and its whole process group is killed and reaped on every path.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "hook", "--harness", harness, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=dict(env), start_new_session=True)
    except OSError:
        return None, b""
    communicate = asyncio.ensure_future(proc.communicate(body))
    try:
        stdout, _ = await asyncio.wait_for(asyncio.shield(communicate), timeout=timeout_s)
        return proc.returncode, stdout or b""
    except asyncio.TimeoutError:
        return None, b""
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.gather(communicate, return_exceptions=True)
        await proc.wait()
