"""vpnbox: on-demand boxed AnyConnect VPN, run as a root LaunchDaemon.

At start it only lays the groundwork: each profile target host gets a TEST-NET
alias on lo0, an in-memory DNS hijack (scutil dynamic store keys pointing at a
small local DNS responder; an /etc/hosts marker block is the fallback when the
resolver check fails), and a listener on alias:port. The VPN is dialed only when
a connection arrives (credentials from the System keychain, second factor pushed
to the user), inside a Docker container network namespace, so host routes never
change. Every footprint (scutil keys, lo0 aliases, sockets) is runtime state and
is removed on exit; the tunnel container is intentionally kept so a restarted
daemon reuses a healthy session.

Constraints: root is required to bind specific addresses, write scutil State:
keys and add lo0 aliases. A root daemon must not execute user-writable code, so
this file is standard-library only, Python 3.9 compatible, staged root-owned and
run by /usr/bin/python3.

Control port (127.0.0.1 only, one line per connection): `dial <profile>` forces
a dial that bypasses the failure cooldown (bounded by CTRL_MIN_GAP) and cancels
an in-flight dial. Replies: `dialing`, `busy`, or `err <reason>`.
"""

from __future__ import annotations

import os
import pwd
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from forward import splice  # noqa: E402

HOSTS = os.environ.get("VPNBOX_HOSTS_FILE", "/etc/hosts")
HOSTS_BAK_DIR = os.environ.get("VPNBOX_HOSTS_BAK_DIR", "/tmp")
TESTMODE = "VPNBOX_HOSTS_FILE" in os.environ
DNS_PORT = int(os.environ.get("VPNBOX_DNS_PORT") or 15353)
CTRL_PORT = int(os.environ.get("VPNBOX_CTRL_PORT") or 15354)
CTRL_MIN_GAP = 20
# Silence after a failed dial grows with consecutive failures and resets on success:
# an external poller hitting the hijacked address cannot turn into a 2FA push storm.
DIAL_COOLDOWN_LADDER = (60, 300, 900)
DIAL_TIMEOUT = 150
PROBE_TTL = 10
REDIAL_MIN_UP = 300
REDIAL_GRACE = 20
FIRST_CONTAINER_PORT = 20001
IMAGE = os.environ.get("VPNBOX_IMAGE", "macos-platform-vpnbox")
DOCKER = os.environ.get("VPNBOX_DOCKER", "/Applications/OrbStack.app/Contents/MacOS/xbin/docker")
ORBCTL = os.environ.get("VPNBOX_ORBCTL", "/Applications/OrbStack.app/Contents/MacOS/xbin/orbctl")
DOCKER_SOCKET = os.environ.get("VPNBOX_DOCKER_SOCKET", "{home}/.orbstack/run/docker.sock")
KEYCHAIN = "/Library/Keychains/System.keychain"
LSOF = "/usr/sbin/lsof"
DIAL_LOG = os.environ.get("VPNBOX_DIAL_LOG", "/tmp/vpnbox-{name}.dial.log")
SCUTIL_KEY = "State:/Network/Service/vpnbox-{index}/DNS"
MARK_BEGIN, MARK_END = "# >>> vpnbox >>>", "# <<< vpnbox <<<"
_REQUEST_ECHO = re.compile(r"(?i)(POST|GET|CONNECT|PUT|HEAD)\s+\S+$")
_FAILURE_WORDS = re.compile(r"fail|error|refus|timed out|denied|unable|invalid", re.I)


def log(msg):
    print(f"[vpnbox] {time.strftime('%H:%M:%S')} {msg}", flush=True)


def _run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kwargs)


class Profile:
    """One profiles.conf line: name | server | authgroup | hijack prefix | host:port,... | description."""

    def __init__(self, line):
        fields = [item.strip() for item in line.split("|")]
        fields += [""] * (6 - len(fields))
        self.name, self.url, self.group, self.prefix, forwards, self.desc = fields[:6]
        self.container = f"vpnbox-{self.name}"
        self.aliases = {}
        self.fwds = []
        for spec in [item for item in forwards.split(",") if item.strip()]:
            host, _, port = spec.strip().rpartition(":")
            if host not in self.aliases:
                self.aliases[host] = f"{self.prefix}.{len(self.aliases) + 1}"
            self.fwds.append([host, int(port), None])

    @property
    def container_fwds(self):
        return ",".join(f"{FIRST_CONTAINER_PORT + i}:{h}:{p}" for i, (h, p, _) in enumerate(self.fwds))


def load_profiles(path):
    """Read profiles, rejecting any that collide on name, hijack prefix or target host.

    Host-side relay ports are assigned globally in order (never derived from the
    prefix, which could map two profiles to the same port).
    """
    raw = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#"):
                raw.append(Profile(line))
    accepted, names, prefixes, hosts = [], set(), set(), set()
    for profile in raw:
        why = None
        if profile.name in names:
            why = "duplicate profile name"
        elif profile.prefix in prefixes:
            why = f"hijack prefix {profile.prefix} is used by another profile"
        elif hosts & set(profile.aliases):
            why = f"target host {', '.join(sorted(hosts & set(profile.aliases)))} is hijacked by another profile"
        if why:
            log(f"skipping profile {profile.name!r}: {why}")
            continue
        names.add(profile.name)
        prefixes.add(profile.prefix)
        hosts |= set(profile.aliases)
        accepted.append(profile)
    port = FIRST_CONTAINER_PORT
    for profile in accepted:
        for forward in profile.fwds:
            forward[2] = port
            port += 1
    return accepted


def dns_reply(query, table):
    """Answer A queries for hijacked names, empty answers for other types, NXDOMAIN otherwise."""
    if len(query) < 12 or int.from_bytes(query[4:6], "big") != 1:
        return None
    index, labels = 12, []
    while index < len(query):
        length = query[index]
        if length == 0:
            index += 1
            break
        if length & 0xC0:
            return None
        labels.append(query[index + 1:index + 1 + length])
        index += 1 + length
    if index + 4 > len(query):
        return None
    qtype = int.from_bytes(query[index:index + 2], "big")
    question = query[12:index + 4]
    name = b".".join(labels).decode("ascii", "replace").lower()
    ip = table.get(name)
    head = query[:2]
    if ip and qtype == 1:
        answer = (b"\xc0\x0c" + b"\x00\x01\x00\x01" + (60).to_bytes(4, "big")
                  + (4).to_bytes(2, "big") + bytes(int(x) for x in ip.split(".")))
        return head + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + question + answer
    if ip:
        return head + b"\x81\x80\x00\x01\x00\x00\x00\x00\x00\x00" + question
    return head + b"\x81\x83\x00\x01\x00\x00\x00\x00\x00\x00" + question


def peer_name(peer, run=_run):
    """Name the process behind a connecting peer, e.g. `ssh(26846)`, for the dial log line."""
    try:
        ip, port = peer[0], int(peer[1])
    except (TypeError, ValueError, IndexError):
        return ""
    try:
        result = run([LSOF, "-nP", f"-iTCP@{ip}:{port}", "-sTCP:ESTABLISHED", "-Fpc"], timeout=3)
    except (OSError, subprocess.SubprocessError):
        return f"{ip}:{port}"
    me, pid = str(os.getpid()), None
    for line in (result.stdout or "").splitlines():
        if line.startswith("p"):
            pid = line[1:].strip()
        elif line.startswith("c") and pid and pid != me:
            return f"{line[1:].strip()}({pid})"
    return f"{ip}:{port}"


def write_atomic(path, text):
    """Replace a file atomically, keeping its mode and (when possible) its owner."""
    st = os.stat(path)
    fd, tmp = tempfile.mkstemp(prefix=".vpnbox-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, st.st_mode & 0o7777)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            log(f"could not keep the owner of {path}; the new file belongs to uid {os.getuid()}")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def strip_hosts_block(text):
    """Remove the vpnbox marker block from hosts-file text."""
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped == MARK_BEGIN:
            skip = True
            continue
        if stripped == MARK_END:
            skip = False
            continue
        if not skip:
            out.append(line)
    return "".join(out)


def scutil_resolver_script(host, key, dns_port=DNS_PORT):
    """scutil commands registering a supplemental resolver for one hijacked host.

    ServerPort must use the numeric form (`#`): a string port is dropped and the
    system then queries 127.0.0.1:53, hanging every lookup of the name.
    """
    return ["d.init", "d.add ServerAddresses * 127.0.0.1", f"d.add ServerPort # {dns_port}",
            f"d.add SupplementalMatchDomains * {host}", "d.add SupplementalMatchOrders * 100000", f"set {key}"]


class Hijack:
    """Host name -> hijack address: scutil in-memory resolvers first, /etc/hosts block as fallback."""

    def __init__(self, table, run=_run):
        self.table = table
        self.mode = None
        self.keys = []
        self._run = run

    def dns_alive(self):
        """Send one real query: registering resolvers that point at a silent port hangs lookups."""
        if not self.table:
            return False
        host, ip = next(iter(self.table.items()))
        body = b"".join(bytes([len(x)]) + x.encode() for x in host.split(".")) + b"\x00"
        query = b"\x5a\x5a\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + body + b"\x00\x01\x00\x01"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1.0)
                sock.sendto(query, ("127.0.0.1", DNS_PORT))
                data, _ = sock.recvfrom(512)
            return data[-4:] == bytes(int(x) for x in ip.split("."))
        except OSError:
            return False

    def _flush_dns(self):
        self._run(["dscacheutil", "-flushcache"])
        self._run(["/bin/launchctl", "kill", "SIGHUP", "system/com.apple.mDNSResponder"])

    def _resolves(self, timeout=8.0):
        """End-to-end check with a bounded wait off the main thread (a bad resolver blocks for a minute)."""
        for _ in range(3):
            result = {}
            ready = threading.Event()

            def probe(out=result, done_ev=ready):
                try:
                    for host, ip in self.table.items():
                        got = {info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)}
                        if ip not in got:
                            out["ok"] = False
                            return
                    out["ok"] = True
                except OSError:
                    out["ok"] = False
                finally:
                    done_ev.set()

            thread = threading.Thread(target=probe, daemon=True)
            thread.start()
            if ready.wait(timeout / 3) and result.get("ok"):
                return True
        return False

    def _scutil(self, script):
        return self._run(["scutil"], input="\n".join(script) + "\n")

    def _scutil_purge(self):
        """Remove resolver keys left by a previous instance that was killed before cleanup."""
        out = self._run(["scutil"], input="list State:/Network/Service/vpnbox-.*/DNS\n").stdout or ""
        for key in re.findall(r"= (State:/Network/Service/vpnbox-[^\s]+)", out):
            self._scutil([f"remove {key}"])
            log(f"removed stale resolver key {key}")

    def up(self):
        if not TESTMODE:
            self._scutil_purge()
        for ip in self.table.values():
            self._run(["ifconfig", "lo0", "alias", ip, "255.255.255.255"])
        if not TESTMODE and not self.dns_alive():
            log("DNS responder is not answering; skipping scutil and using the /etc/hosts fallback")
        elif not TESTMODE:
            for index, host in enumerate(self.table):
                key = SCUTIL_KEY.format(index=index)
                self._scutil(scutil_resolver_script(host, key))
                self.keys.append(key)
            self._flush_dns()
            if self._resolves():
                self.mode = "scutil"
                log(f"hijack active (scutil, in memory): {', '.join(self.table)}")
                return
            log("scutil resolvers did not take effect; falling back to /etc/hosts")
            self._scutil_down()
        self._hosts_up()
        self.mode = "hosts"
        self._flush_dns()
        log(f"hijack active (/etc/hosts marker block): {', '.join(self.table)}")

    def down(self):
        if self.mode == "scutil":
            self._scutil_down()
            self._flush_dns()
        elif self.mode == "hosts":
            self._hosts_down()
            self._flush_dns()
        for ip in self.table.values():
            self._run(["ifconfig", "lo0", "-alias", ip])
        self.mode = None
        log("hijack removed; names resolve publicly again")

    def _scutil_down(self):
        for key in self.keys:
            self._scutil([f"remove {key}"])
        self.keys = []

    def _hosts_up(self):
        with open(HOSTS, encoding="utf-8") as handle:
            text = handle.read()
        fd, backup = tempfile.mkstemp(prefix="vpnbox-hosts-", suffix=".bak", dir=HOSTS_BAK_DIR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        log(f"hosts file backed up to {backup}")
        body = "".join(f"{ip} {host}\n" for host, ip in self.table.items())
        write_atomic(HOSTS, strip_hosts_block(text) + f"{MARK_BEGIN}\n{body}{MARK_END}\n")

    def _hosts_down(self):
        try:
            with open(HOSTS, encoding="utf-8") as handle:
                text = handle.read()
            stripped = strip_hosts_block(text)
            if stripped != text:
                write_atomic(HOSTS, stripped)
        except OSError as exc:
            log(f"removing the hosts block failed: {exc}")


def console_user(run=_run):
    """passwd entry of the GUI console user, or None when nobody is logged in."""
    result = run(["stat", "-f", "%Su", "/dev/console"])
    name = (result.stdout or "").strip()
    if name in ("", "root"):
        return None
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def docker_env(run=_run):
    """Environment reaching the console user's container engine, and that user's name."""
    user = console_user(run)
    if user is None:
        return None, None
    env = dict(os.environ)
    env["DOCKER_HOST"] = "unix://" + DOCKER_SOCKET.format(home=user.pw_dir)
    return env, user.pw_name


def first_failure_line(text, fallback):
    """The first dial-log line naming a failure (request echo lines skipped), else the last line."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        if _REQUEST_ECHO.match(line):
            continue
        if _FAILURE_WORDS.search(line):
            return line[:160]
    return lines[-1][:160] if lines else fallback


class Tunnel:
    """One profile's VPN session: dialed on demand, silenced by a cooldown ladder after failures."""

    def __init__(self, profile, run=_run, popen=subprocess.Popen, clock=time.time, sleep=time.sleep):
        self.p = profile
        self.lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.generation = 0
        self.ok_until = 0.0
        self.last_fail = 0.0
        self.watching = False
        self.forced_at = 0.0
        self.last_reason = ""
        self.fail_streak = 0
        self._run = run
        self._popen = popen
        self._clock = clock
        self._sleep = sleep

    def _docker(self, *args, **kwargs):
        env, _ = docker_env(self._run)
        if env is None:
            return subprocess.CompletedProcess([DOCKER, *args], 1, "", "no console user")
        return self._run([DOCKER, *args], env=env, **kwargs)

    def _healthy(self):
        return self._docker("exec", self.p.container, "/health.sh").returncode == 0

    def _mark_healthy(self, *, bump_generation=False):
        with self._state_lock:
            if bump_generation or self.generation == 0:
                self.generation += 1
            self.ok_until = self._clock() + PROBE_TTL
            self.fail_streak = 0
            gen = self.generation
        self._arm_watch(gen)
        return gen

    def alive(self):
        with self._state_lock:
            if self._clock() < self.ok_until:
                return True
        if self._healthy():
            self._mark_healthy(bump_generation=False)
            return True
        return False

    def cooldown(self):
        """Current silence after failures: the ladder step for the failure streak, capped at the last."""
        with self._state_lock:
            streak = self.fail_streak
        step = min(max(streak, 1), len(DIAL_COOLDOWN_LADDER)) - 1
        return DIAL_COOLDOWN_LADDER[step]

    def record_failure(self):
        """Count one failure and return the log suffix that states the next silence."""
        with self._state_lock:
            self.fail_streak += 1
            self.last_fail = self._clock()
            streak = self.fail_streak
        return f" (failure {streak} in a row; no dial for {self.cooldown()}s)"

    def ensure(self, why="", peer=None):
        """Dial on demand unless alive or still inside the cooldown."""
        with self.lock:
            if self.alive():
                return True
            with self._state_lock:
                last_fail = self.last_fail
            if self._clock() - last_fail < self.cooldown():
                return False
            return self.dial(why or peer_name(peer, self._run))

    def force(self, why="control port"):
        """Operator-requested dial: ignores the cooldown and cancels an in-flight dial; returns at once."""
        with self._state_lock:
            now = self._clock()
            if now - self.forced_at < CTRL_MIN_GAP:
                return "busy"
            self.forced_at = now
        threading.Thread(target=self._force, args=(why,), daemon=True).start()
        return "dialing"

    def _force(self, why):
        if self.lock.locked():
            log(f"[{self.p.name}] cancelling the in-flight dial for a new one (trigger: {why})")
            self._docker("rm", "-f", self.p.container)
        with self.lock:
            if self.alive():
                self.stop()
                self._sleep(1.0)
            with self._state_lock:
                self.generation += 1
                self.watching = False
                self.ok_until = 0.0
                self.last_fail = 0.0
            self.dial(why)

    def credentials(self):
        """(user, password) from the System keychain item `vpnbox-<profile>`."""
        item = f"vpnbox-{self.p.name}"
        secret = self._run(["security", "find-generic-password", "-s", item, "-w", KEYCHAIN])
        meta = self._run(["security", "find-generic-password", "-s", item, KEYCHAIN])
        user = ""
        for line in (meta.stdout or "").splitlines():
            if '"acct"' in line:
                user = line.split("=")[-1].strip().strip('"')
        if secret.returncode or not user:
            return None, None
        return user, secret.stdout.rstrip("\n")

    def dial_argv(self):
        """`docker run` argv; secrets are absent (they go through stdin)."""
        publish = []
        for index, (_, _, host_port) in enumerate(self.p.fwds):
            publish += ["-p", f"127.0.0.1:{host_port}:{FIRST_CONTAINER_PORT + index}"]
        return [DOCKER, "run", "--rm", "-i", "--name", self.p.container, "--cap-add", "NET_ADMIN",
                "--device", "/dev/net/tun", *publish, "-e", f"VPN_URL={self.p.url}",
                "-e", f"VPN_AUTHGROUP={self.p.group}", "-e", f"FORWARDS={self.p.container_fwds}", IMAGE]

    def _start_engine(self, user):
        log("container engine is not running; starting OrbStack GUI app")
        uid = str(pwd.getpwnam(user).pw_uid)
        self._run(["launchctl", "asuser", uid, "sudo", "-u", user, "/usr/bin/open", "-g", "-a", "/Applications/OrbStack.app"])
        for _ in range(30):
            if self._docker("info").returncode == 0:
                return
            self._sleep(1)

    def dial(self, why=""):
        user, password = self.credentials()
        if not user:
            log(f"[{self.p.name}] no credentials in the System keychain{self.record_failure()}")
            return False
        env, console = docker_env(self._run)
        if console is None:
            log(f"[{self.p.name}] no GUI console user; the container engine is unreachable, not dialing")
            return False
        if self._docker("info").returncode != 0:
            self._start_engine(console)
        with self._state_lock:
            self.generation += 1
            self.watching = False
            self.ok_until = 0.0
        self._docker("rm", "-f", self.p.container)
        dial_log = DIAL_LOG.format(name=self.p.name)
        trigger = f" (trigger: {why})" if why else ""
        log(f"[{self.p.name}] dialing{self._start_note()}...{trigger}")
        with open(dial_log, "w") as log_handle:
            proc = self._popen(self.dial_argv(), stdin=subprocess.PIPE, stdout=log_handle, stderr=log_handle,
                               text=True, env=env)
        try:
            proc.stdin.write(f"{user}\n{password}\n")
            proc.stdin.flush()
            proc.stdin.close()
        except OSError:
            log(f"[{self.p.name}] the dial process closed its input early")
        del password
        deadline = self._clock() + DIAL_TIMEOUT
        while True:
            self._sleep(2)
            if proc.poll() is not None:
                self.last_reason = self._fail_reason()
                log(f"[{self.p.name}] dial failed: {self.last_reason}{self.record_failure()}")
                return False
            if self._healthy():
                log(f"[{self.p.name}] tunnel is up")
                self._mark_healthy(bump_generation=True)
                return True
            if self._clock() >= deadline:
                break
        self.last_reason = self._fail_reason(fallback="the dial log is empty")
        self._docker("rm", "-f", self.p.container)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log(f"[{self.p.name}] not up within {DIAL_TIMEOUT}s; this dial was stopped: {self.last_reason}"
            f"{self.record_failure()}")
        return False

    def _start_note(self):
        if self.fail_streak and self.last_reason:
            return f", previous dial: {self.last_reason[:60]}"
        return ""

    def _fail_reason(self, fallback=None):
        try:
            with open(DIAL_LOG.format(name=self.p.name), encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            text = ""
        default = fallback or f"container exited; see {DIAL_LOG.format(name=self.p.name)}"
        return first_failure_line(text, default)

    def _arm_watch(self, generation=None):
        with self._state_lock:
            if generation is None:
                generation = self.generation
            if generation != self.generation or self.watching:
                return
            self.watching = True
            started = self._clock()
        threading.Thread(target=self._watch, args=(started, generation), daemon=True).start()

    def _watch(self, started, generation=None):
        """Redial once after a drop, but only for sessions that lived at least REDIAL_MIN_UP.

        A dial that dies immediately is never retried automatically, and a failed
        redial goes through ensure() (cooldown ladder) without re-arming a watcher.
        Delayed watchers from superseded generations never invalidate a newer tunnel.
        """
        if generation is None:
            with self._state_lock:
                generation = self.generation
        self._docker("wait", self.p.container)
        with self._state_lock:
            if generation != self.generation:
                return
            self.watching = False
            self.ok_until = 0.0
        lived = self._clock() - started
        if lived < REDIAL_MIN_UP:
            log(f"[{self.p.name}] tunnel died after {int(lived)}s (< {REDIAL_MIN_UP}s); "
                "not redialing automatically, waiting for the next connection")
            return
        log(f"[{self.p.name}] tunnel dropped after {int(lived / 60)} min; redialing in {REDIAL_GRACE}s, "
            "back to on-demand if that fails")
        self._sleep(REDIAL_GRACE)
        with self._state_lock:
            if generation != self.generation:
                return
        self.ensure(why="automatic redial")

    def stop(self):
        self._docker("stop", self.p.container)


class Service:
    """Listeners, DNS responder, control port and the per-profile tunnels."""

    def __init__(self, conf):
        self.profiles = load_profiles(conf)
        table = {}
        for profile in self.profiles:
            table.update(profile.aliases)
        self.hijack = Hijack(table)
        self.tunnels = {profile.name: Tunnel(profile) for profile in self.profiles}
        self.socks = []
        self.dnssock = None
        self.ctrlsock = None
        self.stopping = False

    def start(self):
        # The DNS responder must answer before resolvers are registered (see Hijack.dns_alive).
        if not TESTMODE:
            self.dnssock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.dnssock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.dnssock.bind(("127.0.0.1", DNS_PORT))
            threading.Thread(target=self._dns_loop, daemon=True).start()
            log(f"DNS responder ready (127.0.0.1:{DNS_PORT})")
        self.start_control()
        self.hijack.up()
        for profile in self.profiles:
            for host, port, host_port in profile.fwds:
                listener = socket.socket()
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((profile.aliases[host], port))
                listener.listen(64)
                self.socks.append(listener)
                threading.Thread(target=self._accept_loop, args=(listener, profile, host_port), daemon=True).start()
                log(f"ready: {host}:{port} -> {profile.aliases[host]}:{port} (dial on demand)")

    def start_control(self, port=None):
        """Listen on the loopback control port and serve one line per connection."""
        self.ctrlsock = socket.socket()
        self.ctrlsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ctrlsock.bind(("127.0.0.1", CTRL_PORT if port is None else port))
        self.ctrlsock.listen(8)
        threading.Thread(target=self._ctrl_loop, daemon=True).start()
        log(f"control port ready (127.0.0.1:{self.ctrlsock.getsockname()[1]}, `dial <profile>` dials now)")
        return self.ctrlsock.getsockname()[1]

    def _dns_loop(self):
        while True:
            try:
                data, addr = self.dnssock.recvfrom(512)
            except OSError:
                return
            reply = dns_reply(data, self.hijack.table)
            if reply:
                try:
                    self.dnssock.sendto(reply, addr)
                except OSError:
                    log("DNS reply could not be sent")

    def control_reply(self, line):
        """Answer one control-port line. Arguments are lookup keys only and never reach a command line."""
        command, _, arg = line.strip().partition(" ")
        if command != "dial":
            return "err only `dial <profile>` is accepted"
        if arg not in self.tunnels:
            return f"err no profile {arg!r} (known: {','.join(sorted(self.tunnels))})"
        return self.tunnels[arg].force()

    def _ctrl_loop(self):
        while True:
            try:
                conn, _ = self.ctrlsock.accept()
            except OSError:
                return
            threading.Thread(target=self._ctrl_one, args=(conn,), daemon=True).start()

    def _ctrl_one(self, conn):
        try:
            conn.settimeout(5)
            line = conn.recv(128).decode("utf-8", "replace")
            conn.sendall((self.control_reply(line) + "\n").encode())
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop(self, listener, profile, host_port):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve_one, args=(conn, profile, host_port), daemon=True).start()

    def _serve_one(self, conn, profile, host_port):
        try:
            peer = conn.getpeername()
        except OSError:
            peer = None
        if not self.tunnels[profile.name].ensure(peer=peer):
            conn.close()
            return
        try:
            target = socket.create_connection(("127.0.0.1", host_port), timeout=10)
        except OSError:
            conn.close()
            return
        splice(conn, target)

    def stop(self, *_):
        if self.stopping:
            return
        self.stopping = True
        log("stop signal received; removing the hijack")
        for sock in [*self.socks, *([self.ctrlsock] if self.ctrlsock else [])]:
            try:
                sock.close()
            except OSError:
                pass
        # Tunnel containers stay up on purpose: a restarted daemon reuses a healthy session.
        self.hijack.down()
        os._exit(0)


def main():
    conf = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                              "profiles.conf")
    log("starting")
    service = Service(conf)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, service.stop)
    service.start()
    log("ready (no connection, no dial, no VPN session held)")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
