"""Per-account Colab runtime keepalive rounds.

Colab reclaims a runtime after its kernel stops executing for a while;
background processes do not count as execution. Each round reads every
registry account's own sessions.json (minus its exclude list) and:

1. treats a session as in use when its `last_execution` changed since the last
   round (someone ran code) or when it is first seen;
2. runs a short probe exec on in-use sessions; the exec is the keepalive and
   reports VM work (colab-mcp jobs, GPU compute processes, CPU-busy non-Colab
   processes, or a /content/.keepalive marker);
3. waits at most `wait` seconds for each probe; a probe queued behind a busy
   cell counts as "kernel busy" and is collected in a later round, with at most
   one pending probe per session;
4. after `idle_rounds` consecutive rounds without work, stops probing so the
   server reclaims the runtime normally; a later exec reactivates the session.

Never creates, stops, restarts or unassigns runtimes and never kills processes.
Its only sessions.json writes are the CLI's own exec bookkeeping.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import time
from typing import Any

from mpcore.fs import write_file_locked

from .keepalive_probe import PROBE, Context, pid_is_probe, read_result, spawn_probe
from .slots import Account, try_exclusive_lock

MAX_PENDING_S = 6 * 3600  # Older pending probes are no longer waited for (never killed).
LOG_MAX = 1_000_000
_SESSION_READ_ATTEMPTS = 10


@dataclass(frozen=True)
class RoundSettings:
    """Tunables of one keepalive round."""

    wait: float = 40.0
    idle_rounds: int = 3


def legacy_root(env: Mapping[str, str] | None = None) -> Path:
    """Return the old single-account keepalive directory (COLAB_KEEPALIVE_DIR or ~/.local/state/colab-keepalive)."""
    env = os.environ if env is None else env
    return Path(env.get("COLAB_KEEPALIVE_DIR") or Path.home() / ".local/state/colab-keepalive")


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_mapping(path: Path) -> dict | None:
    """Return the {name: dict} mapping, None when unreadable or malformed; FileNotFoundError propagates."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or any(not isinstance(k, str) or not k or not isinstance(v, dict)
                                         for k, v in data.items()):
        return None
    return data


def _read_state(ctx: Context) -> dict | None:
    # A missing state file is empty state; a damaged one skips the round instead of resetting progress.
    try:
        return _read_mapping(ctx.state)
    except FileNotFoundError:
        return {}


def _read_sessions(account: Account) -> dict | None:
    # Missing, truncated or unreadable files skip the round; only a valid {} means no sessions.
    for _ in range(_SESSION_READ_ATTEMPTS):
        try:
            data = _read_mapping(account.sessions)
        except FileNotFoundError:
            return None
        if data is not None:
            return data
        time.sleep(0.3)
    return None


def _read_exclude(ctx: Context) -> set[str] | None:
    paths = [ctx.root / "exclude"]
    if ctx.legacy_dir is not None:
        paths.append(ctx.legacy_dir / "exclude")
    for path in paths:
        try:
            lines = path.read_text().splitlines()
        except (FileNotFoundError, UnicodeError):
            continue
        except OSError:
            return None  # An unreadable exclude list must not lead to probing excluded sessions.
        return {ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")}
    return set()


def _exec_key(session: dict | None) -> str | None:
    last = (session or {}).get("last_execution")
    return json.dumps(last) if last else None


def _log(ctx: Context, line: str) -> None:
    path = ctx.root / "keepalive.log"
    try:
        if path.exists() and path.stat().st_size > LOG_MAX:
            path.replace(path.with_suffix(".log.1"))
        with open(path, "a") as stream:
            stream.write(line + "\n")
    except OSError:
        pass  # Logging is best effort; state.json remains the record.


def _has_work(probe: dict) -> bool:
    return bool(probe.get("jobs") or probe.get("gpu") or probe.get("busy") or probe.get("marker"))


def _work_text(probe: dict) -> str:
    parts = []
    for key in ("jobs", "gpu"):
        if probe.get(key):
            parts.append("%s:%s" % (key, probe[key]))
    if probe.get("busy"):
        parts.append("busy:%d" % len(probe["busy"]))
    if probe.get("marker"):
        parts.append("marker")
    return ",".join(parts) or "none"


def _clear_pending(entry: dict) -> None:
    for key in ("pid", "pid_at", "pid_account"):
        entry.pop(key, None)


def run_account(account: Account, *, legacy_dir: Path | None = None,
                settings: RoundSettings = RoundSettings()) -> int:
    """Run one round for one account under its own non-blocking lock; never retries via another account."""
    ctx = Context(account, legacy_dir)
    ctx.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with try_exclusive_lock(ctx.root / ".lock") as held:
        if not held:
            return 0  # The previous round for this account is still running.
        return _run_locked(ctx, settings)


def _collect_pending(ctx: Context, name: str, entry: dict) -> dict[str, Any] | None:
    """Return the result for a recorded pending probe, or None when the session needs a new probe."""
    previous = entry.get("pid")
    if previous is None:
        return None
    fresh = (time.time() - entry.get("pid_at", 0)) < MAX_PENDING_S
    if fresh and entry.get("pid_account") == ctx.account.account_id:
        verdict = pid_is_probe(ctx, previous, name)
        if verdict:
            return {"result": "busy", "why": "probe pending"}
        if verdict is None:
            # Unverifiable: neither collect nor respawn; MAX_PENDING_S eventually gives it up.
            return {"result": "pending", "why": "probe unverified"}
    result = read_result(ctx, name, None)
    _clear_pending(entry)
    return result


def _run_locked(ctx: Context, settings: RoundSettings) -> int:
    sessions = _read_sessions(ctx.account)
    state = _read_state(ctx)
    exclude = _read_exclude(ctx)
    unreadable = ("sessions.json" if sessions is None else "state.json" if state is None
                  else "exclude" if exclude is None else None)
    if unreadable:
        _log(ctx, "%s - skipped round: %s unreadable" % (_utcnow(), unreadable))
        return 0
    write_file_locked(ctx.probe, PROBE.encode("utf-8"), mode="atomic", file_mode=0o600)
    state = {k: v for k, v in state.items() if k in sessions}
    now = _utcnow()
    results: dict[str, dict] = {}
    spawned: dict[str, Any] = {}
    for name, session in sessions.items():
        key = _exec_key(session)
        entry = state.get(name)
        if entry is None:
            entry = state[name] = {"active": True, "idle": 0, "seen": key, "since": now}
        if name in exclude:
            entry["last"] = "excluded"
            continue
        if key != entry.get("seen"):  # Someone else executed: in use.
            entry.update(active=True, idle=0, seen=key)
        if not entry.get("active"):
            continue
        collected = _collect_pending(ctx, name, entry)
        if collected is not None:
            results[name] = collected
            continue
        process, failure = spawn_probe(ctx, name)
        if failure:
            results[name] = failure
            continue
        entry.update(pid=process.pid, pid_at=time.time(), pid_account=ctx.account.account_id)
        spawned[name] = process

    deadline = time.time() + settings.wait
    while spawned and time.time() < deadline:
        for name, process in list(spawned.items()):
            rc = process.poll()
            if rc is not None:
                results[name] = read_result(ctx, name, rc)
                _clear_pending(state[name])
                del spawned[name]
        if spawned:
            time.sleep(0.5)
    for name in spawned:  # Still running: keep the child, collect next round.
        results[name] = {"result": "busy", "why": "probe pending"}

    after = _read_sessions(ctx.account)
    for name, result in results.items():
        entry = state[name]
        kind = result["result"]
        was_active = entry.get("active")
        if kind == "ok":
            probe = result["probe"]
            entry["idle"] = 0 if _has_work(probe) else entry.get("idle", 0) + 1
            entry["work"] = _work_text(probe)
            if entry["idle"] >= settings.idle_rounds:
                entry["active"] = False
        elif kind == "busy":
            entry["idle"] = 0
            entry["work"] = "kernel busy"
        elif kind == "gone":
            entry["active"] = False
            entry["work"] = "gone"
        entry["last"] = kind if kind != "error" else "error:%s" % result.get("why")
        entry["at"] = now
        if after is not None and name in after:
            entry["seen"] = _exec_key(after[name])  # Absorb this round's own exec bookkeeping.
        note = " -> dormant" if was_active and not entry.get("active") else ""
        _log(ctx, "%s %s %s work=%s idle=%d%s" % (now, name, entry["last"], entry.get("work", "-"),
                                                   entry.get("idle", 0), note))
    write_file_locked(ctx.state, json.dumps(state, indent=1, sort_keys=True).encode("utf-8"),
                      mode="atomic", file_mode=0o600)
    return 0


def status_account(account: Account, *, legacy_dir: Path | None = None) -> int:
    """Print one account's keepalive state and recent log, labelled by slot number only. Read-only."""
    ctx = Context(account, legacy_dir)
    state = _read_state(ctx)
    exclude = _read_exclude(ctx)
    print("-- slot %s --" % account.slot)
    if state is None or exclude is None:
        print("unreadable: existing records kept; a read failure is not treated as empty state.")
        return 0
    if not state:
        print("no records yet (the agent has not run, or there are no local Colab sessions).")
    for name in sorted(state):
        entry = state[name]
        flag = "excluded" if name in exclude else ("active" if entry.get("active") else "dormant")
        print("%-24s %-8s last=%-14s work=%-14s idle=%s at=%s" % (
            name, flag, entry.get("last", "-"), entry.get("work", "-"), entry.get("idle", 0), entry.get("at", "-")))
    try:
        tail = (ctx.root / "keepalive.log").read_text().splitlines()[-8:]
    except OSError:
        tail = []
    if tail:
        print("-- recent log --")
        print("\n".join(tail))
    return 0
