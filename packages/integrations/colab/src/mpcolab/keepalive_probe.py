"""Detached keepalive probes, each bound to one account and one existing session.

A probe is `colab exec -s <session> -f <probe.py>` run through the account's
fixed-identity plan. The exec is itself a kernel execution (the keepalive) and
reports whether the VM still has work. A busy kernel queues the probe behind
the running cell, so probes run detached and may finish in a later round. They
are never killed: the CLI may be writing sessions.json. CLI output can contain
token-bearing URLs, so it lands in a private 0600 file that is deleted after
classification; only result categories are logged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any

from mpcore.process import run_argv

from .plan import cli_plan
from .slots import Account, AccountError

TAG = "@@COLAB_KEEPALIVE@@"
EXEC_TIMEOUT = 30  # Passed to `colab exec --timeout`: upper bound of the probe body.
PS_TIMEOUT_S = 5.0
_RUN_CONTROLS = ("COLAB_KEEPALIVE_DIR", "COLAB_KEEPALIVE_CLI", "COLAB_SESSIONS_FILE",
                 "COLAB_KEEPALIVE_IDLE_ROUNDS", "COLAB_KEEPALIVE_WAIT")

# Runs inside the VM kernel. Everything lives in one function that is deleted
# afterwards, leaving no names in the user's kernel namespace.
PROBE = r'''
def __colab_keepalive_probe():
    import json, os, subprocess, time
    out = {"v": 1}
    root = "/content/.colab_mcp/jobs"
    jobs = 0
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    for n in names:
        if n.endswith(".json") and not os.path.exists(os.path.join(root, n[:-5] + ".exit")):
            try:
                with open(os.path.join(root, n)) as f:
                    os.kill(int(json.load(f)["pid"]), 0)
                jobs += 1
            except Exception:
                pass
    out["jobs"] = jobs
    try:
        r = subprocess.run(["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=15)
        out["gpu"] = sum(1 for x in r.stdout.split() if x.strip().isdigit())
    except Exception:
        out["gpu"] = 0
    # Built-in Colab services briefly use CPU while relaying this exec; they are not work.
    infra = ("jupyter-server", "kernel_manager_proxy", "colab-fileshim", "/datalab/", "oom_monitor",
             "docker-init", "sshd", "DriveFS", "/usr/colab/", "/usr/local/colab/")
    me = os.getpid()
    def ticks():
        d = {}
        try:
            pids = os.listdir("/proc")
        except OSError:
            return d
        for p in pids:
            if not p.isdigit() or int(p) == me:
                continue
            try:
                with open("/proc/%s/stat" % p) as f:
                    st = f.read().rsplit(")", 1)[1].split()
                d[int(p)] = int(st[11]) + int(st[12])
            except Exception:
                pass
        return d
    a = ticks()
    time.sleep(1.0)
    b = ticks()
    hz = os.sysconf("SC_CLK_TCK")
    busy = []
    for p, t in b.items():
        if p in a and (t - a[p]) / hz >= 0.10:
            try:
                with open("/proc/%d/cmdline" % p, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
            except Exception:
                continue
            if cmd and not any(s in cmd for s in infra):
                busy.append(cmd[:60])
    out["busy"] = busy[:5]
    out["marker"] = os.path.exists("/content/.keepalive")
    print("@@COLAB_KEEPALIVE@@" + json.dumps(out))
__colab_keepalive_probe()
del __colab_keepalive_probe
'''


@dataclass(frozen=True)
class Context:
    """Account-local keepalive paths; never switches the process HOME, auth or module globals."""

    account: Account
    legacy_dir: Path | None = None

    @property
    def root(self) -> Path:
        return self.account.keepalive_dir

    @property
    def state(self) -> Path:
        return self.root / "state.json"

    @property
    def probe(self) -> Path:
        return self.root / "probe.py"

    @property
    def pending(self) -> Path:
        return self.root / "pending"


def classify(rc: int | None, text: str) -> dict[str, Any]:
    """Classify probe output as ok (with the probe report), gone, busy, or error."""
    for line in text.splitlines():
        if line.startswith(TAG):
            try:
                return {"result": "ok", "probe": json.loads(line[len(TAG):])}
            except ValueError:
                return {"result": "error", "why": "unparsable probe"}
    if "not found" in text or "appears to be lost" in text:
        return {"result": "gone"}
    # A kernel-side TimeoutError surfaced by the CLI also means the kernel is busy.
    if re.search(r"^\s*TimeoutError\b", text, re.M):
        return {"result": "busy"}
    return {"result": "error", "why": "rc=%s" % rc}


def pending_file(ctx: Context, name: str) -> Path:
    """Return the collision-free private output file for the session's probe."""
    return ctx.pending / (hashlib.sha256(name.encode()).hexdigest() + ".out")


def probe_args(ctx: Context, name: str) -> list[str]:
    """Return the exact `colab exec` arguments of the account's probe for one session."""
    return ["exec", "-s", name, "-f", str(ctx.probe), "--timeout", str(EXEC_TIMEOUT)]


def inherited_for_cli(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the parent environment for cli_plan without keepalive run controls."""
    inherited = dict(os.environ if env is None else env)
    for key in _RUN_CONTROLS:
        inherited.pop(key, None)
    return inherited


def spawn_probe(ctx: Context, name: str) -> tuple[subprocess.Popen | None, dict[str, Any] | None]:
    """Start a detached probe through the account's fixed-identity plan, output into a 0600 file.

    The probe must outlive this round and stream into a private file; it is never
    killed, so mpcore.process.ManagedProcess (supervised, output discarded) does not fit.
    """
    try:
        inherited = inherited_for_cli()
        argv, env = cli_plan(ctx.account, probe_args(ctx, name), inherited=inherited)
    except AccountError:
        return None, {"result": "error", "why": "account CLI unavailable"}
    # The adapter must reload this same registry even if a plan blanks the path.
    if inherited.get("COLAB_ACCOUNTS_FILE"):
        env["COLAB_ACCOUNTS_FILE"] = inherited["COLAB_ACCOUNTS_FILE"]
    env = {**env, "COLAB_CLI_ASSIGN_RETRIES": "0"}
    ctx.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    ctx.pending.mkdir(parents=True, exist_ok=True, mode=0o700)
    out = pending_file(ctx, name)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT,
                                   start_new_session=True, env=env)
    except OSError as exc:
        out.unlink(missing_ok=True)
        return None, {"result": "error", "why": type(exc).__name__}
    finally:
        os.close(fd)
    return process, None


def read_result(ctx: Context, name: str, rc: int | None) -> dict[str, Any]:
    """Classify and delete the session's probe output file."""
    out = pending_file(ctx, name)
    try:
        text = out.read_text(errors="replace")
    except OSError:
        text = ""
    finally:
        out.unlink(missing_ok=True)
    return classify(rc, text)


def pid_alive(pid: Any) -> bool:
    """Return whether pid names a live process (signal 0 only)."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def pid_is_probe(ctx: Context, pid: Any, name: str) -> bool | None:
    """Return True for this account's probe of this session, False if definitely not, None if unverifiable.

    The command line must end with this account's exact probe arguments; a
    not-yet-exec'd adapter must also name this account. Unverifiable PIDs stay
    pending until the caller's maximum pending age gives them up.
    """
    if not pid_alive(pid):
        return False
    try:
        result = run_argv(["ps", "-ww", "-o", "command=", "-p", str(pid)], timeout=PS_TIMEOUT_S)
    except OSError:
        return None
    if result.timed_out:
        return None
    if result.returncode:
        # `ps -p` also fails for a PID that exited meanwhile; only then is it definitely gone.
        return None if pid_alive(pid) else False
    command = result.stdout.decode("utf-8", errors="replace").strip()
    args = probe_args(ctx, name)
    # ps may print paths containing spaces unquoted; accept raw and quoted spellings.
    tails = (" " + " ".join(args), " " + shlex.join(args))
    tail = next((s for s in tails if command.endswith(s)), None)
    if tail is None:
        return False
    try:
        head = shlex.split(command[:-len(tail)])
    except ValueError:
        return None
    if "--account" in head:
        return len(head) >= 4 and head[-3:] == ["--account", ctx.account.account_id, "--"]
    return bool(head)
