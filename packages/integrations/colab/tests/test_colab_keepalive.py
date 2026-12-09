"""Keepalive tests: real rounds in subprocesses against a fake CLI, plus in-process multi-account rounds.

Everything runs in temp directories with fake CLIs, a fake interpreter, fake
`ps` and mocked Popen; no network, runtime creation or real sessions.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from colab_testkit import child_env
from mpcolab import keepalive_cli, keepalive_probe as kp
from mpcolab.keepalive import RoundSettings
from mpcolab.keepalive_probe import TAG, Context, pending_file, pid_is_probe, probe_args
from mpcolab.slots import AccountError

FAKE_PS = {
    "fail": '#!/bin/sh\necho "ps: operation not permitted" >&2\nexit 1\n',
    "hang": "#!/bin/sh\nexec sleep 30\n",
}

FAKE_CLI = r'''
import json, os, sys, time
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(argv) + "\n")
if not argv or argv[0] != "exec":
    sys.exit(2)
name = argv[argv.index("-s") + 1]
ctl = json.load(open(os.environ["FAKE_CTL"]))
beh = ctl.get(name, {})
if "release_file" in beh:
    deadline = time.monotonic() + 30
    while not os.path.exists(beh["release_file"]):
        if time.monotonic() >= deadline:
            sys.exit("fixture probe never released")
        time.sleep(0.02)
time.sleep(beh.get("sleep", 0))
mode = beh.get("mode", "ok")
if mode == "gone":
    print("[colab] Session '%s' not found." % name)
    sys.exit(1)
if mode == "busy":
    print("Traceback (most recent call last):")
    print("  File \"x.py\", line 1, in <module>")
    print("TimeoutError: timed out")
    sys.exit(1)
sess_path = os.environ["FAKE_SESSIONS"]
d = json.load(open(sess_path))
d[name]["last_execution"] = [argv[argv.index("-f") + 1], None,
                             time.strftime("%Y-%m-%d %H:%M:%S") + "." + str(time.time_ns() % 1000000)]
json.dump(d, open(sess_path, "w"))
probe = {"v": 1, "jobs": beh.get("jobs", 0), "gpu": beh.get("gpu", 0),
         "busy": beh.get("busy", []), "marker": beh.get("marker", False)}
print("@@COLAB_KEEPALIVE@@" + json.dumps(probe))
'''

# Stands in for the plan's managed interpreter: checks the plan shape and account
# environment, then runs the account CLI the way the adapter would.
FAKE_PYTHON = r'''
import json, os, sys
want = json.loads(os.environ["FAKE_PLAN"])
a = sys.argv[1:]
got = {"argv": a[:7], "HOME": os.environ.get("HOME"), "COLAB_ACCOUNT": os.environ.get("COLAB_ACCOUNT"),
       "COLAB_BIN": os.environ.get("COLAB_BIN"), "ADC": os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
       "RETRIES": os.environ.get("COLAB_CLI_ASSIGN_RETRIES")}
if got != want:
    with open(os.environ["FAKE_LOG"] + ".plan-error", "a") as f:
        f.write(json.dumps(got) + "\n")
    sys.exit(3)
os.execve(want["COLAB_BIN"], [want["COLAB_BIN"], *a[7:]], dict(os.environ))
'''


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Round:
    """One account registry, fake CLI and fake interpreter in a private temp tree."""

    ACCOUNT = "fixture"

    def __init__(self, root: Path):
        self.root = root
        self.state = root / "state"
        self.sessions = root / "sessions.json"
        self.ctl = root / "ctl.json"
        self.log = root / "exec.log"
        self.cli = root / "colab"
        self.cli.write_text(f"#!{sys.executable}\n" + FAKE_CLI)
        self.cli.chmod(0o755)
        self.excl = self.state / "exclude"
        self.state.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.python = root / "fake-python"
        self.python.write_text(f"#!{sys.executable}\n" + FAKE_PYTHON)
        self.python.chmod(0o755)
        self.registry = root / "registry.json"
        self.adc = self.home / "adc.json"  # Intentionally absent: no credentials exist anywhere.
        self.registry.write_text(json.dumps({"accounts": [{
            "account_id": self.ACCOUNT, "auth": "adc", "slot": 1, "home": str(self.home), "adc": str(self.adc),
            "sessions": str(self.sessions), "keepalive_dir": str(self.state), "cli": str(self.cli)}]}))
        self.registry.chmod(0o600)
        self.wait = "10"
        self.set_sessions({"s1": {"endpoint": "e1"}})
        self.set_ctl({})

    def set_sessions(self, d):
        self.sessions.write_text(json.dumps({k: {"name": k, "endpoint": v.get("endpoint", k),
                                                 "last_execution": v.get("last_execution")} for k, v in d.items()}))

    def set_ctl(self, d):
        self.ctl.write_text(json.dumps(d))

    def peer_exec(self, name):
        d = json.loads(self.sessions.read_text())
        d[name]["last_execution"] = ["peer.py", None, "2026-11-10 12:00:%02d.000000" % (len(self.log_lines()) % 60)]
        self.sessions.write_text(json.dumps(d))

    def run_round(self, *, path_prefix: str | None = None, mode: str = "run"):
        plan = {"argv": ["-B", "-P", "-m", "mpcolab.account_exec", "--account", self.ACCOUNT, "--"],
                "HOME": str(self.home), "COLAB_ACCOUNT": self.ACCOUNT, "COLAB_BIN": str(self.cli),
                "ADC": str(self.adc), "RETRIES": "0"}
        env = child_env(HOME=str(self.home), COLAB_ACCOUNTS_FILE=str(self.registry),
                        COLAB_ACCOUNT_PYTHON=str(self.python), COLAB_KEEPALIVE_WAIT=self.wait,
                        FAKE_LOG=str(self.log), FAKE_CTL=str(self.ctl), FAKE_SESSIONS=str(self.sessions),
                        FAKE_PLAN=json.dumps(plan))
        if path_prefix:
            env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "")
        result = subprocess.run([sys.executable, "-B", "-P", "-m", "mpcolab.keepalive_cli", mode], env=env,
                                capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        plan_error = Path(str(self.log) + ".plan-error")
        assert not plan_error.exists(), plan_error.read_text()
        return result

    def fake_ps(self, mode):
        bindir = self.root / ("fake-ps-" + mode)
        bindir.mkdir(exist_ok=True)
        (bindir / "ps").write_text(FAKE_PS[mode])
        (bindir / "ps").chmod(0o755)
        return str(bindir)

    def log_lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def exec_count(self, name=None):
        return sum(1 for ln in self.log_lines()
                   if name is None or json.loads(ln)[json.loads(ln).index("-s") + 1] == name)

    def state_of(self, name):
        return json.loads((self.state / "state.json").read_text()).get(name, {})

    def reset_log(self):
        self.log.write_text("")

    def set_pending(self, name, pid, pid_at):
        d = json.loads((self.state / "state.json").read_text())
        d[name].update(pid=pid, pid_at=pid_at, pid_account=self.ACCOUNT)
        (self.state / "state.json").write_text(json.dumps(d))

    def wait_gone(self, pid):
        deadline = time.time() + 30
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.2)
        assert not pid_alive(pid), "probe still running after 30s"


@pytest.fixture
def ka(tmp_path):
    return Round(tmp_path)


def test_idle_session_goes_dormant_after_three_rounds_and_stays_quiet(ka):
    ka.set_ctl({"s1": {"jobs": 0}})
    for _ in range(3):
        ka.run_round()
    assert ka.exec_count("s1") == 3
    assert ka.state_of("s1")["active"] is False
    ka.reset_log()
    ka.run_round()
    ka.run_round()
    # Our own probe changed last_execution; without absorbing it into `seen` this would reactivate.
    assert ka.exec_count() == 0, "dormant session was probed again after our own exec"


def test_session_with_work_stays_active(ka):
    ka.set_ctl({"s1": {"jobs": 1}})
    for _ in range(5):
        ka.run_round()
    assert ka.exec_count("s1") == 5
    st = ka.state_of("s1")
    assert st["active"] is True and st["idle"] == 0 and "jobs:1" in st["work"]


def test_gpu_busy_and_marker_each_count_as_work(ka):
    for ctl in ({"s1": {"gpu": 1}}, {"s1": {"marker": True}}, {"s1": {"busy": ["python train.py"]}}):
        ka.reset_log()
        ka.set_ctl(ctl)
        ka.set_sessions({"s1": {"endpoint": "e1"}})
        for _ in range(4):
            ka.run_round()
        assert ka.state_of("s1")["active"], ctl


def test_peer_exec_reactivates_dormant_session(ka):
    ka.set_ctl({"s1": {"jobs": 0}})
    for _ in range(3):
        ka.run_round()
    assert ka.state_of("s1")["active"] is False
    ka.reset_log()
    ka.peer_exec("s1")
    ka.run_round()
    assert ka.exec_count("s1") == 1
    assert ka.state_of("s1")["active"] or ka.state_of("s1")["idle"] == 1


def test_excluded_session_is_never_probed(ka):
    ka.excl.write_text("# excluded\ns1\n")
    ka.set_ctl({"s1": {"jobs": 1}})
    for _ in range(3):
        ka.run_round()
    assert ka.exec_count() == 0
    assert ka.state_of("s1")["last"] == "excluded"
    ka.excl.write_text("")  # Control: without the exclusion the same fake CLI is reached.
    ka.run_round()
    assert ka.exec_count("s1") == 1


def test_busy_kernel_keeps_session_active_and_resets_idle(ka):
    ka.set_ctl({"s1": {"mode": "busy"}})
    for _ in range(4):
        ka.run_round()
    assert ka.state_of("s1")["active"] is True
    assert ka.state_of("s1")["work"] == "kernel busy"
    ka.set_ctl({"s1": {"jobs": 0}})
    for _ in range(2):
        ka.run_round()
    assert ka.state_of("s1")["active"], "idle counting should restart from zero after busy"


def test_gone_session_goes_dormant_then_is_forgotten(ka):
    ka.set_ctl({"s1": {"mode": "gone"}})
    ka.run_round()
    assert ka.state_of("s1")["active"] is False
    assert ka.state_of("s1")["last"] == "gone"
    ka.set_sessions({})
    ka.run_round()
    assert ka.state_of("s1") == {}


def test_only_exec_subcommand_is_ever_called(ka):
    ka.set_sessions({"s1": {"endpoint": "e1"}, "s2": {"endpoint": "e2"}})
    ka.set_ctl({"s1": {"jobs": 1}, "s2": {"mode": "gone"}})
    for _ in range(3):
        ka.run_round()
    assert ka.log_lines()
    assert all(json.loads(ln)[0] == "exec" for ln in ka.log_lines())


def test_overlapping_run_exits_without_probing(ka):
    ka.set_ctl({"s1": {"jobs": 1}})
    with open(ka.state / ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        ka.run_round()
    assert ka.exec_count() == 0
    ka.run_round()  # Control: once the lock is released the same configuration probes.
    assert ka.exec_count("s1") == 1


def test_log_and_state_never_contain_command_lines(ka):
    ka.set_ctl({"s1": {"busy": ["python train.py --api-key=SUPERSECRET-123"]}})
    ka.run_round()
    blob = (ka.state / "keepalive.log").read_text() + (ka.state / "state.json").read_text()
    assert "SUPERSECRET" not in blob and "train.py" not in blob
    assert "busy:1" in blob
    assert list((ka.state / "pending").glob("*.out")) == [], "probe output file left behind"
    assert (ka.state / "state.json").stat().st_mode & 0o777 == 0o600
    assert (ka.state / "probe.py").read_text() == kp.PROBE


def test_slow_probe_is_pending_not_duplicated_then_collected(ka):
    ka.wait = "0.5"
    release = ka.root / "release-probe"
    ka.set_ctl({"s1": {"jobs": 1, "release_file": str(release)}})
    ka.run_round()
    state = ka.state_of("s1")
    assert state["work"] == "kernel busy"
    pid = state["pid"]
    try:
        deadline = time.monotonic() + 10
        while not ka.exec_count("s1") and pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ka.exec_count("s1") == 1, "fixture probe never reached the fake CLI"
        assert pid_alive(pid)
        ka.run_round()
        assert ka.state_of("s1").get("pid") == pid, "the first probe was not kept pending"
        assert ka.exec_count("s1") == 1, "a second probe was started while the first is pending"
    finally:
        release.touch()
        ka.wait_gone(pid)
    ka.run_round()  # Collect the result; no new probe this round.
    assert ka.state_of("s1")["last"] == "ok"
    assert "jobs:1" in ka.state_of("s1")["work"]
    assert "pid" not in ka.state_of("s1")
    assert ka.exec_count("s1") == 1


def test_reused_pid_is_not_mistaken_for_a_probe(ka):
    ka.set_ctl({"s1": {"jobs": 0}})
    ka.run_round()
    ka.set_pending("s1", os.getpid(), time.time())  # A live PID that is not this account's probe.
    ka.reset_log()
    ka.run_round()
    assert ka.state_of("s1").get("work") != "kernel busy", "reused pid treated as a pending probe"
    assert "pid" not in ka.state_of("s1")
    ka.run_round()
    assert ka.exec_count("s1") == 1


@pytest.mark.parametrize(("mode", "sleep"), [("fail", 8), ("hang", 12)])
def test_unverifiable_pending_probe_is_kept_without_duplicate(ka, mode, sleep):
    ka.wait = "0.5"
    ka.set_ctl({"s1": {"jobs": 1, "sleep": sleep}})
    ka.run_round()
    pid = ka.state_of("s1")["pid"]
    ka.run_round(path_prefix=ka.fake_ps(mode))
    assert pid_alive(pid), "probe ended before the unverifiable check; raise its sleep"
    assert ka.state_of("s1").get("pid") == pid, "pending probe abandoned on ps %s" % mode
    assert ka.state_of("s1")["last"] == "pending"
    assert ka.exec_count("s1") == 1, "a second probe was started while ps could not verify the first"
    ka.wait_gone(pid)
    ka.run_round()  # With ps working again, collect that probe's result without a new one.
    assert ka.state_of("s1")["last"] == "ok"
    assert "jobs:1" in ka.state_of("s1")["work"]
    assert "pid" not in ka.state_of("s1")
    assert ka.exec_count("s1") == 1


def test_unverifiable_pending_older_than_max_age_is_given_up_then_reprobed(ka):
    ka.set_ctl({"s1": {"jobs": 0}})
    ka.run_round()
    ka.set_pending("s1", os.getpid(), 1.0)  # Live PID, start time far beyond the maximum age.
    ka.reset_log()
    broken_ps = ka.fake_ps("fail")
    ka.run_round(path_prefix=broken_ps)
    assert "pid" not in ka.state_of("s1"), "stale unverifiable probe was never given up"
    assert ka.exec_count() == 0
    ka.run_round(path_prefix=broken_ps)
    assert ka.exec_count("s1") == 1, "no new probe after the stale one was given up"


def test_dead_pending_probe_is_cleared_then_reprobed_without_ps(ka):
    ka.set_ctl({"s1": {"jobs": 0}})
    ka.run_round()
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    ka.set_pending("s1", gone.pid, time.time())
    ka.reset_log()
    broken_ps = ka.fake_ps("fail")
    ka.run_round(path_prefix=broken_ps)
    assert "pid" not in ka.state_of("s1"), "dead probe kept as pending"
    assert ka.exec_count() == 0
    ka.run_round(path_prefix=broken_ps)
    assert ka.exec_count("s1") == 1, "no new probe after the dead one was cleared"


def test_unreadable_sessions_file_skips_round_without_wiping_state(ka):
    ka.set_ctl({"s1": {"jobs": 1}})
    ka.run_round()
    before = json.loads((ka.state / "state.json").read_text())
    assert "s1" in before
    ka.reset_log()
    ka.sessions.write_text("{truncated")
    ka.run_round()
    assert "skipped" in (ka.state / "keepalive.log").read_text()
    assert ka.exec_count() == 0
    assert json.loads((ka.state / "state.json").read_text()) == before, "state was wiped"
    ka.set_sessions({"s1": {"endpoint": "e1"}})
    ka.run_round()
    assert ka.exec_count("s1") == 1


def test_status_subprocess_reports_slot_without_executing(ka):
    ka.set_ctl({"s1": {"jobs": 1}})
    ka.run_round()
    ka.reset_log()
    out = ka.run_round(mode="status").stdout
    assert out.startswith("-- slot 1 --")
    assert "s1" in out and "active" in out and ka.ACCOUNT not in out
    assert ka.exec_count() == 0


def test_usage_errors_exit_2(tmp_path):
    result = subprocess.run([sys.executable, "-B", "-P", "-m", "mpcolab.keepalive_cli", "stop"],
                            env=child_env(HOME=str(tmp_path)), capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and result.stderr.strip() == keepalive_cli.USAGE


# In-process multi-account rounds with mocked process primitives.

class FakeRegistry:
    def __init__(self, accounts, default=None, legacy=None):
        self.accounts = tuple(accounts)
        self.default_account = default
        self.legacy_account = legacy

    def resolve(self, alias=None):
        found = [a for a in self.accounts if a.account_id == (alias or self.default_account)]
        if len(found) != 1:
            raise AccountError("unknown or ambiguous account")
        return found[0]


class Accounts:
    def __init__(self, root: Path, monkeypatch):
        self.root = root
        self.accounts = []
        for slot, (alias, auth) in enumerate((("alpha", "adc"), ("beta", "oauth2"), ("gamma", "adc")), 1):
            home = root / alias
            home.mkdir()
            account = SimpleNamespace(account_id=alias, slot=slot, auth=auth, home=home,
                                      sessions=home / "sessions.json", keepalive_dir=home / "keepalive")
            self.accounts.append(account)
            self.set_sessions(account, {"shared": {"last_execution": None}})
        self.registry = FakeRegistry(self.accounts)
        self.old = root / "old-keepalive"
        self.old.mkdir()
        self.plans, self.calls, self.live, self.commands, self.kill_calls = [], [], {}, {}, []
        self.behavior = {}
        self.pid = 20000
        monkeypatch.setattr(keepalive_cli, "load_registry", lambda: self.registry)
        monkeypatch.setattr(kp, "cli_plan", self.cli_plan)
        monkeypatch.setattr(kp.subprocess, "Popen", self.popen)
        monkeypatch.setattr(kp, "run_argv", self.ps)
        monkeypatch.setattr(kp.os, "kill", self.kill)
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        monkeypatch.setenv("COLAB_KEEPALIVE_WAIT", "1")
        monkeypatch.setenv("COLAB_KEEPALIVE_DIR", str(self.old))
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "poisoned-caller-adc")
        monkeypatch.setenv("COLAB_MCP_AUTH", "poisoned-caller-auth")
        self.monkeypatch = monkeypatch

    def set_sessions(self, account, sessions):
        account.sessions.write_text(json.dumps(sessions))

    def state(self, account):
        return json.loads((account.keepalive_dir / "state.json").read_text())

    def save_state(self, account, state):
        account.keepalive_dir.mkdir(exist_ok=True)
        (account.keepalive_dir / "state.json").write_text(json.dumps(state))

    def cli_plan(self, account, args, inherited=None):
        assert args[0] == "exec"
        assert inherited is not None
        self.plans.append((account.account_id, list(args), dict(inherited)))
        env = {k: v for k, v in inherited.items() if k not in {"HOME", "GOOGLE_APPLICATION_CREDENTIALS", "COLAB_MCP_AUTH"}}
        env.update(HOME=str(account.home), COLAB_MCP_AUTH=account.auth)
        if account.auth == "adc":
            env["GOOGLE_APPLICATION_CREDENTIALS"] = str(account.home / "fake-adc.json")
        return [sys.executable, "-B", "-P", "-m", "mpcolab.account_exec", "--account", account.account_id, "--",
                *args], env

    def popen(self, argv, **kw):
        alias = argv[argv.index("--account") + 1]
        account = self.registry.resolve(alias)
        args = argv[argv.index("--") + 1:]
        assert args[0] == "exec", "only existing-session probes are permitted"
        name = args[args.index("-s") + 1]
        assert name in json.loads(account.sessions.read_text())
        assert args[args.index("-f") + 1] == str(account.keepalive_dir / "probe.py")
        assert kw["env"]["HOME"] == str(account.home)
        assert kw["env"]["COLAB_MCP_AUTH"] == account.auth
        assert kw["env"]["COLAB_CLI_ASSIGN_RETRIES"] == "0"
        assert os.fstat(kw["stdout"]).st_mode & 0o777 == 0o600
        assert kw["start_new_session"] is True
        self.calls.append((alias, name, list(argv), dict(kw["env"])))
        behavior = self.behavior.get((alias, name), "ok")
        if behavior == "spawn-error":
            raise FileNotFoundError("SECRET-URL-MUST-NOT-LOG")
        self.pid += 1
        pid = self.pid
        if behavior == "gone":
            output, rc = "Session not found", 1
        elif behavior == "error":
            output, rc = "SECRET-URL-MUST-NOT-LOG", 1
        else:
            output = TAG + json.dumps({"jobs": 1, "gpu": 0, "busy": ["train SECRET"], "marker": False})
            rc = 0
        if behavior != "pending":
            os.write(kw["stdout"], output.encode())
        self.live[pid] = behavior == "pending"
        # After the adapter execs, the CLI command no longer names the account but keeps its unique -f path.
        self.commands[pid] = " ".join(["/fake/colab", *args])
        return SimpleNamespace(pid=pid, poll=lambda: None if self.live[pid] else rc)

    def kill(self, pid, sig):
        self.kill_calls.append((pid, sig))
        assert sig == 0, "keepalive must never kill a probe"
        if not self.live.get(pid):
            raise ProcessLookupError()

    def ps(self, argv, **kw):
        assert argv[:4] == ["ps", "-ww", "-o", "command="]
        return SimpleNamespace(returncode=0, stdout=self.commands.get(int(argv[-1]), "").encode(), timed_out=False)

    def run_main(self, mode="run"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = keepalive_cli.main([mode])
        return rc, out.getvalue(), err.getvalue()


@pytest.fixture
def multi(tmp_path, monkeypatch):
    root = tmp_path / "keepalive accounts"  # A space in every path exercises quoted ps output.
    root.mkdir()
    return Accounts(root, monkeypatch)


def test_arbitrary_registry_accounts_same_session_and_credentials_isolated(multi):
    before = dict(os.environ)
    assert multi.run_main()[0] == 0
    assert [(a, s) for a, s, *_ in multi.calls] == [(a.account_id, "shared") for a in multi.accounts]
    assert dict(os.environ) == before, "parent auth/HOME was mutated"
    assert len({str(pending_file(Context(a), "shared")) for a in multi.accounts}) == 3
    for a in multi.accounts:
        assert multi.state(a)["shared"]["last"] == "ok"
        assert "SECRET" not in (a.keepalive_dir / "keepalive.log").read_text() + (a.keepalive_dir / "state.json").read_text()
        assert (a.keepalive_dir / "probe.py").exists()
        assert list((a.keepalive_dir / "pending").iterdir()) == []
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in multi.calls[1][3]
    for _, _, inherited in multi.plans:
        assert "COLAB_KEEPALIVE_DIR" not in inherited and "COLAB_KEEPALIVE_WAIT" not in inherited


def test_exclude_is_scoped_to_one_account(multi):
    a = multi.accounts[1]
    a.keepalive_dir.mkdir()
    (a.keepalive_dir / "exclude").write_text("shared\n")
    multi.run_main()
    assert [x[0] for x in multi.calls] == ["alpha", "gamma"]
    assert multi.state(a)["shared"]["last"] == "excluded"


def test_pending_same_name_not_duplicated_and_output_collected_per_account(multi):
    for a in multi.accounts:
        multi.behavior[a.account_id, "shared"] = "pending"
    multi.monkeypatch.setenv("COLAB_KEEPALIVE_WAIT", "0")
    multi.run_main()
    assert len(multi.calls) == 3
    pids = {a.account_id: multi.state(a)["shared"]["pid"] for a in multi.accounts}
    multi.run_main()
    assert len(multi.calls) == 3
    a = multi.accounts[1]
    multi.live[pids[a.account_id]] = False
    pending_file(Context(a), "shared").write_text(TAG + '{"marker":true}')
    multi.run_main()
    assert len(multi.calls) == 3
    assert "pid" not in multi.state(a)["shared"]
    assert multi.state(a)["shared"]["work"] == "marker"
    assert "pid" in multi.state(multi.accounts[0])["shared"]


def test_pid_identity_requires_account_and_session_and_exact_probe(multi):
    a, b = multi.accounts[:2]
    ctx, other = Context(a), Context(b)
    pid = 30001
    multi.live[pid] = True
    multi.commands[pid] = " ".join(["/fake/colab", *probe_args(ctx, "shared")])
    assert pid_is_probe(ctx, pid, "shared") is True
    assert pid_is_probe(other, pid, "shared") is False
    assert pid_is_probe(ctx, pid, "shared-extra") is False
    multi.commands[pid] = shlex.join([sys.executable, "-B", "-P", "-m", "mpcolab.account_exec",
                                      "--account", b.account_id, "--", *probe_args(ctx, "shared")])
    assert pid_is_probe(ctx, pid, "shared") is False
    multi.commands[pid] = shlex.join([sys.executable, "-B", "-P", "-m", "mpcolab.account_exec",
                                      "--account", a.account_id, "--", *probe_args(ctx, "shared")])
    assert pid_is_probe(ctx, pid, "shared") is True
    multi.commands[pid] = "colab exec -s shared -f unrelated.py --timeout 30"
    assert pid_is_probe(ctx, pid, "shared") is False


def test_pid_check_separates_unverifiable_from_definitely_gone(multi):
    ctx = Context(multi.accounts[0])
    pid = 30002
    multi.live[pid] = True
    multi.commands[pid] = " ".join(["/fake/colab", *probe_args(ctx, "shared")])

    def ps_unavailable(argv, **kw):
        raise OSError("ps")

    unverifiable = {"ps error": lambda argv, **kw: SimpleNamespace(returncode=1, stdout=b"", timed_out=False),
                    "ps timeout": lambda argv, **kw: SimpleNamespace(returncode=None, stdout=b"", timed_out=True),
                    "ps unavailable": ps_unavailable}
    for label, ps in unverifiable.items():
        multi.monkeypatch.setattr(kp, "run_argv", ps)
        assert pid_is_probe(ctx, pid, "shared") is None, label

    def exited_meanwhile(argv, **kw):
        multi.live[pid] = False
        return SimpleNamespace(returncode=1, stdout=b"", timed_out=False)

    multi.monkeypatch.setattr(kp, "run_argv", exited_meanwhile)
    assert pid_is_probe(ctx, pid, "shared") is False

    def must_not_run(argv, **kw):
        raise AssertionError("ps called for a dead pid")

    multi.monkeypatch.setattr(kp, "run_argv", must_not_run)
    assert pid_is_probe(ctx, pid, "shared") is False


def test_copied_foreign_pid_is_not_treated_as_own_pending(multi):
    a, b = multi.accounts[:2]
    multi.monkeypatch.setenv("COLAB_KEEPALIVE_WAIT", "0")
    multi.behavior[b.account_id, "shared"] = "pending"
    multi.run_main()
    multi.save_state(a, {"shared": dict(multi.state(b)["shared"])})
    multi.calls.clear()
    multi.run_main()
    assert "pid" not in multi.state(a)["shared"]
    assert multi.state(a)["shared"]["last"] != "busy"
    assert "pid" in multi.state(b)["shared"]
    assert ("alpha", "shared") not in [(x[0], x[1]) for x in multi.calls]


def test_missing_or_corrupt_sessions_preserve_each_accounts_state(multi):
    multi.run_main()
    snapshots = {a.account_id: (a.keepalive_dir / "state.json").read_bytes() for a in multi.accounts}
    multi.accounts[0].sessions.unlink()
    multi.accounts[1].sessions.write_text("{truncated")
    multi.calls.clear()
    multi.run_main()
    assert [x[0] for x in multi.calls] == ["gamma"]
    for a in multi.accounts[:2]:
        assert (a.keepalive_dir / "state.json").read_bytes() == snapshots[a.account_id]
        assert "skipped" in (a.keepalive_dir / "keepalive.log").read_text()


def test_missing_sessions_does_not_delete_pending_output(multi):
    a = multi.accounts[0]
    multi.monkeypatch.setenv("COLAB_KEEPALIVE_WAIT", "0")
    multi.behavior[a.account_id, "shared"] = "pending"
    multi.run_main()
    path = pending_file(Context(a), "shared")
    path.write_text("partial output")
    state = (a.keepalive_dir / "state.json").read_bytes()
    a.sessions.unlink()
    multi.run_main()
    assert path.read_text() == "partial output"
    assert (a.keepalive_dir / "state.json").read_bytes() == state


def test_corrupt_state_is_not_replaced_with_empty_or_legacy_progress(multi):
    a = multi.accounts[0]
    multi.registry.legacy_account = a.account_id
    multi.save_state(a, {})
    path = a.keepalive_dir / "state.json"
    path.write_text("{truncated")
    (multi.old / "state.json").write_text(json.dumps({"shared": {"active": True}}))
    multi.run_main()
    assert path.read_text() == "{truncated"
    assert "alpha" not in [x[0] for x in multi.calls]


def test_legacy_exclude_only_for_explicit_alias_and_files_unchanged(multi):
    (multi.old / "exclude").write_text("shared\n")
    before = {p: p.read_bytes() for p in multi.old.iterdir()}
    multi.registry.legacy_account = "gamma"  # Never assumed to be the first or default account.
    multi.run_main()
    assert [x[0] for x in multi.calls] == ["alpha", "beta"]
    assert multi.state(multi.accounts[2])["shared"]["last"] == "excluded"
    assert {p: p.read_bytes() for p in multi.old.iterdir()} == before
    assert multi.registry.default_account is None


def test_legacy_without_explicit_alias_is_not_read(multi):
    (multi.old / "state.json").write_text("{bad legacy should not block any account")
    (multi.old / "exclude").write_text("shared\n")
    multi.run_main()
    assert len(multi.calls) == 3


def test_old_state_and_probe_output_are_not_read_even_for_legacy_alias(multi):
    a = multi.accounts[0]
    multi.registry.legacy_account = a.account_id
    pid = 40001
    multi.live[pid] = True
    (multi.old / "state.json").write_text(json.dumps(
        {"shared": {"active": False, "idle": 3, "seen": None, "pid": pid, "pid_at": time.time()}}))
    (multi.old / "pending").mkdir()
    (multi.old / "pending" / "shared.out").write_text(TAG + '{"marker":true}')
    before = {p: p.read_bytes() for p in multi.old.rglob("*") if p.is_file()}
    multi.run_main()
    assert [x[0] for x in multi.calls] == ["alpha", "beta", "gamma"]
    assert multi.state(a)["shared"]["work"] == "jobs:1,busy:1"
    assert pid not in [p for p, _ in multi.kill_calls], "old pending PID was consulted"
    assert {p: p.read_bytes() for p in multi.old.rglob("*") if p.is_file()} == before


def test_corrupt_old_state_does_not_block_legacy_alias(multi):
    multi.registry.legacy_account = "beta"
    (multi.old / "state.json").write_text("{truncated")
    multi.run_main()
    assert [x[0] for x in multi.calls] == ["alpha", "beta", "gamma"]
    assert multi.state(multi.accounts[1])["shared"]["last"] == "ok"


def test_failures_are_not_retried_using_another_account(multi):
    multi.behavior["alpha", "shared"] = "spawn-error"
    multi.behavior["beta", "shared"] = "error"
    multi.behavior["gamma", "shared"] = "gone"
    multi.run_main()
    assert [(x[0], x[1]) for x in multi.calls] == [("alpha", "shared"), ("beta", "shared"), ("gamma", "shared")]
    assert multi.state(multi.accounts[0])["shared"]["last"] == "error:FileNotFoundError"
    assert multi.state(multi.accounts[1])["shared"]["last"] == "error:rc=1"
    assert multi.state(multi.accounts[2])["shared"]["last"] == "gone"
    for a in multi.accounts:
        assert "SECRET" not in (a.keepalive_dir / "keepalive.log").read_text()


def test_account_plan_error_does_not_fallback(multi):
    original = multi.cli_plan

    def fail_one(account, args, inherited=None):
        if account.account_id == "beta":
            raise AccountError("SECRET")
        return original(account, args, inherited)

    multi.monkeypatch.setattr(kp, "cli_plan", fail_one)
    multi.run_main()
    assert [x[0] for x in multi.calls] == ["alpha", "gamma"]
    assert multi.state(multi.accounts[1])["shared"]["last"] == "error:account CLI unavailable"


def test_account_lock_does_not_block_other_accounts(multi):
    a = multi.accounts[1]
    a.keepalive_dir.mkdir()
    with open(a.keepalive_dir / ".lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        multi.run_main()
    assert [x[0] for x in multi.calls] == ["alpha", "gamma"]
    assert not (a.keepalive_dir / "state.json").exists()


def test_status_is_account_qualified_and_never_executes(multi):
    for a in multi.accounts:
        multi.save_state(a, {"shared": {"active": a.auth == "adc", "last": "ok"}})
    rc, out, err = multi.run_main("status")
    assert rc == 0, err
    for number, a in enumerate(multi.accounts, 1):
        assert "-- slot %s --" % number in out
        assert a.account_id not in out
    assert out.count("shared") == 3
    assert multi.calls == [] and multi.plans == []


def test_status_uses_explicit_slots_without_changing_pending_identity(multi):
    a = multi.accounts[1]
    a.slot = 7
    multi.monkeypatch.setenv("COLAB_KEEPALIVE_WAIT", "0")
    multi.behavior[a.account_id, "shared"] = "pending"
    multi.run_main()
    before = (a.keepalive_dir / "state.json").read_bytes()
    assert multi.state(a)["shared"]["pid_account"] == "beta"
    multi.calls.clear()
    rc, out, err = multi.run_main("status")
    assert rc == 0, err
    assert "-- slot 7 --" in out and "-- slot 2 --" not in out and "beta" not in out
    assert (a.keepalive_dir / "state.json").read_bytes() == before
    assert multi.calls == []


def test_unconfigured_registry_is_explicit_and_has_no_side_effects(multi):
    before = set(multi.root.rglob("*"))

    def unconfigured():
        raise AccountError("SECRET")

    multi.monkeypatch.setattr(keepalive_cli, "load_registry", unconfigured)
    rc, out, err = multi.run_main()
    assert rc == 2 and "unconfigured" in err and "SECRET" not in err
    assert multi.calls == [] and multi.plans == []
    assert set(multi.root.rglob("*")) == before


def test_duplicate_account_state_root_fails_closed(multi):
    multi.accounts[1].keepalive_dir = multi.accounts[0].keepalive_dir
    rc, out, err = multi.run_main()
    assert rc == 2 and "unconfigured" in err
    assert multi.calls == []


def test_state_root_equal_to_legacy_dir_fails_closed(multi):
    multi.accounts[2].keepalive_dir = multi.old
    rc, out, err = multi.run_main()
    assert rc == 2 and "unconfigured" in err
    assert multi.calls == []


def test_pending_names_are_collision_free(multi):
    ctx = Context(multi.accounts[0])
    assert pending_file(ctx, "a/b") != pending_file(ctx, "a_b")


def test_account_cli_registry_path_preserved_and_legacy_overrides_not_forwarded(multi):
    registry_file = multi.root / "registry.json"
    original = multi.cli_plan

    def blank_registry(account, args, inherited=None):
        for key in ("COLAB_KEEPALIVE_DIR", "COLAB_SESSIONS_FILE", "COLAB_KEEPALIVE_CLI"):
            assert key not in inherited
        argv, env = original(account, args, inherited)
        env["COLAB_ACCOUNTS_FILE"] = ""
        return argv, env

    multi.monkeypatch.setenv("COLAB_ACCOUNTS_FILE", str(registry_file))
    multi.monkeypatch.setenv("COLAB_SESSIONS_FILE", "/must-not-use/sessions.json")
    multi.monkeypatch.setenv("COLAB_KEEPALIVE_CLI", "/must-not-use/colab")
    multi.monkeypatch.setattr(kp, "cli_plan", blank_registry)
    multi.run_main()
    assert len(multi.calls) == 3
    for _, _, _, env in multi.calls:
        assert env["COLAB_ACCOUNTS_FILE"] == str(registry_file)


def test_only_valid_empty_sessions_forgets_state_not_read_failure(multi):
    multi.run_main()
    a = multi.accounts[1]
    multi.set_sessions(a, {})
    multi.run_main()
    assert multi.state(a) == {}
    assert "shared" in multi.state(multi.accounts[0])


def test_settings_from_env_defaults_and_overrides():
    assert keepalive_cli.settings_from_env({}) == RoundSettings(wait=40.0, idle_rounds=3)
    assert keepalive_cli.settings_from_env({"COLAB_KEEPALIVE_WAIT": "0.5", "COLAB_KEEPALIVE_IDLE_ROUNDS": "5"}) == \
        RoundSettings(wait=0.5, idle_rounds=5)
    with pytest.raises(ValueError):
        keepalive_cli.settings_from_env({"COLAB_KEEPALIVE_IDLE_ROUNDS": "many"})
