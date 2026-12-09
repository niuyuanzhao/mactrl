"""Host card: monitored-alias inventory, `ssh -G` pre-checks and remote/local resource sampling."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import ctypes
import ctypes.util
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
import yaml

from mpcore.fs import write_file_locked
from mpcore.process import ProcessResult, run_argv
from mpcore.cache import ObservedSource
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok

ProbeRunner = Callable[[Sequence[str], bytes | None, float], ProcessResult]

ALIAS_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
LOCAL_ALIAS = "local"
REMOTE_PROBE = """\
echo "#S1"; grep -E "^cpu " /proc/stat
sleep 0.25
echo "#S2"; grep -E "^cpu " /proc/stat
echo "#LOAD"; cat /proc/loadavg
echo "#UP"; cut -d" " -f1 /proc/uptime
echo "#NCPU"; nproc
echo "#MEM"; grep -E "^(MemTotal|MemAvailable|SwapTotal|SwapFree):" /proc/meminfo
echo "#DF"; df -P -k / | tail -1
echo "#GPU"; nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu \
--format=csv,noheader,nounits 2>/dev/null
echo "#END"
"""
_HOSTS_HEADER = (
    "# Monitored hosts, edited by the control panel host card (hand edits use the same format).\n"
    "#\n"
    "# Only aliases are stored: HostName/Port/User/ProxyCommand live in ~/.ssh/config, so the\n"
    "# monitor always reaches the same machine that `ssh <alias>` reaches.\n"
    "#\n"
    "# `alias: local` is reserved for this machine and is sampled without ssh.\n"
)
_HOST_CPU_LOAD_INFO = 3
_CPU_STATE_MAX = 4
_LOG = logging.getLogger(__name__)

SUN_PATH_MAX = 103
"""Usable bytes of a macOS `sockaddr_un.sun_path` (104 including the terminating NUL)."""
MUX_SOCKET_NAME_MAX = 40
"""Longest control socket name placed in the mux directory: `%C` expands to a 40-hex SHA-1 digest."""
MUX_TEMP_SUFFIX = 17
"""ssh binds `<ControlPath>.<16 random characters>` before renaming it onto the final path."""
MUX_DIR_MAX_BYTES = SUN_PATH_MAX - 1 - MUX_SOCKET_NAME_MAX - MUX_TEMP_SUFFIX
_SHORT_MUX_SUBDIR = ("Library", "Caches", "mpws-mux")


def mux_dir_fits(path: Path) -> bool:
    """Report whether `<path>/<socket name>.<temp suffix>` always fits in a unix socket path."""
    return len(os.fsencode(path)) <= MUX_DIR_MAX_BYTES


def short_mux_dir(cache_dir: Path, home: Path) -> Path:
    """Pick the ssh control socket directory: `cache_dir/host-mux` when short enough, else a per-user Caches dir.

    Pure: nothing is created. Raises ValueError when neither candidate fits a unix socket path.
    """
    candidates = (
        cache_dir / "host-mux",
        home.joinpath(*_SHORT_MUX_SUBDIR),
        home / ".cache" / "mpws-mux",
    )
    for candidate in candidates:
        if mux_dir_fits(candidate):
            return candidate
    raise ValueError(f"no ssh control socket directory fits {SUN_PATH_MAX} bytes; "
                     f"set control-panel.hosts.mux_dir to an absolute path of at most {MUX_DIR_MAX_BYTES} bytes")


class HostsSettings(BaseModel):
    """Inventory location and SSH sampling limits for the host card."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    hosts_file: Path | None = None
    legacy_hosts_file: Path | None = None
    mux_dir: Path | None = None
    ssh_bin: str = "ssh"
    connect_timeout_s: int = Field(default=6, ge=1, le=60)
    mux_persist_s: int = Field(default=60, ge=0, le=3600)
    sample_timeout_s: float = Field(default=12.0, gt=0, le=120)
    max_hosts: int = Field(default=32, ge=1, le=256)

    @field_validator("mux_dir")
    @classmethod
    def _socket_dir(cls, value: Path | None) -> Path | None:
        if value is not None and (not value.is_absolute() or not mux_dir_fits(value)):
            raise ValueError(f"mux_dir must be an absolute path of at most {MUX_DIR_MAX_BYTES} bytes "
                             "(unix socket path limit)")
        return value


def migrate_legacy_hosts_file(
    legacy_path: Path | str,
    target_path: Path | str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy a legacy ``hosts.yaml`` into ``target_path`` once without overwriting an existing file.

    Returns ``{"status": "migrated" | "would_migrate" | "exists" | "missing" | "invalid", "count": int}``.
    The legacy source file is read-only and never modified.
    """
    source = Path(legacy_path).expanduser()
    target = Path(target_path).expanduser()
    if os.path.lexists(target):
        return {"status": "exists", "count": 0}
    try:
        raw_text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"status": "missing", "count": 0}
    except OSError as exc:
        _LOG.warning("legacy hosts inventory %s is unreadable: %s", source, exc)
        return {"status": "invalid", "count": 0}
    try:
        doc = yaml.safe_load(raw_text) or {}
    except (yaml.YAMLError, ValueError) as exc:
        _LOG.warning("legacy hosts inventory %s failed to parse: %s", source, exc)
        return {"status": "invalid", "count": 0}
    if not isinstance(doc, dict):
        return {"status": "invalid", "count": 0}
    hosts = clean_hosts(doc.get("hosts"))
    if dry_run:
        return {"status": "would_migrate", "count": len(hosts)}
    body = yaml.safe_dump({"hosts": hosts}, allow_unicode=True, sort_keys=False, default_flow_style=False)
    text = _HOSTS_HEADER + body
    try:
        write_file_locked(target, text.encode("utf-8"), mode="create_exclusive", file_mode=0o644)
    except FileExistsError:
        return {"status": "exists", "count": 0}
    return {"status": "migrated", "count": len(hosts)}


def clean_hosts(raw: Any) -> list[dict[str, str]]:
    """Reduce parsed YAML to `[{alias, label}]`, silently skipping invalid or duplicate entries."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        alias = item.get("alias")
        if not isinstance(alias, str) or not ALIAS_OK.match(alias) or alias in seen:
            continue
        seen.add(alias)
        label = item.get("label")
        out.append({"alias": alias, "label": (label if isinstance(label, str) else "")[:64]})
    return out


def classify_ssh_failure(rc: int | None, stderr: str) -> tuple[str, str]:
    """Map an ssh failure to unresolved/refused/denied/unreachable/probe_failed/failed with its message."""
    err = (stderr or "").strip()
    low = err.lower()
    if "could not resolve hostname" in low or "name or service not known" in low:
        return "unresolved", err
    if "connection refused" in low:
        return "refused", err
    if "permission denied" in low or "too many authentication failures" in low:
        return "denied", err
    if any(s in low for s in ("operation timed out", "connection timed out", "no route to host",
                              "network is unreachable")):
        return "unreachable", err
    if rc == 127 or "command not found" in low:
        return "probe_failed", err
    return "failed", err


def cpu_pct(s1: str, s2: str) -> float | None:
    """CPU busy percent between two `/proc/stat` cpu lines; None when no jiffy elapsed (unknown, not zero)."""
    try:
        a = [int(x) for x in s1.split()[1:]]
        b = [int(x) for x in s2.split()[1:]]
    except (ValueError, AttributeError):
        return None
    if len(a) < 5 or len(b) < 5:
        return None
    dt = sum(b) - sum(a)
    di = (b[3] + b[4]) - (a[3] + a[4])
    if dt <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)


def parse_remote_probe(text: str) -> dict[str, Any]:
    """Parse the remote probe output; a missing `#END` is `truncated` with no metric keys at all."""
    if "#END" not in (text or ""):
        return {"state": "truncated"}
    sec: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        if line.startswith("#"):
            cur = line.strip()
            sec[cur] = []
        elif cur:
            sec[cur].append(line)
    g = sec.get
    out: dict[str, Any] = {"state": "ok"}
    s1, s2 = g("#S1") or [], g("#S2") or []
    out["cpu"] = cpu_pct(s1[0], s2[0]) if s1 and s2 else None
    if load := g("#LOAD"):
        try:
            out["load"] = [float(x) for x in load[0].split()[:3]]
        except ValueError:
            out["load"] = None
    for key, section, cast in (("uptime", "#UP", lambda v: int(float(v))), ("ncpu", "#NCPU", int)):
        if rows := g(section):
            try:
                out[key] = cast(rows[0])
            except ValueError:
                pass
    mem: dict[str, int] = {}
    for line in g("#MEM") or []:
        parts = line.split()
        if len(parts) >= 2:
            try:
                mem[parts[0].rstrip(":")] = int(parts[1])
            except ValueError:
                pass
    if "MemTotal" in mem and "MemAvailable" in mem:
        out["mem"] = {"used_kb": mem["MemTotal"] - mem["MemAvailable"], "total_kb": mem["MemTotal"]}
    if "SwapTotal" in mem and "SwapFree" in mem:
        out["swap"] = {"used_kb": mem["SwapTotal"] - mem["SwapFree"], "total_kb": mem["SwapTotal"]}
    if df := g("#DF"):
        parts = df[0].split()
        if len(parts) >= 4:
            try:
                out["disk"] = {"used_kb": int(parts[2]), "total_kb": int(parts[1])}
            except ValueError:
                pass
    gpus = []
    for line in g("#GPU") or []:
        fields = [x.strip() for x in line.split(",")]
        if not line.strip() or len(fields) < 5 or not fields[0]:
            continue
        gpu: dict[str, Any] = {"name": fields[0]}
        for key, raw in (("util", fields[1]), ("mem_used_mib", fields[2]), ("mem_total_mib", fields[3]),
                         ("temp", fields[4])):
            try:
                gpu[key] = round(float(raw))
            except (ValueError, OverflowError):
                pass
        if not ("mem_used_mib" in gpu and "mem_total_mib" in gpu):
            gpu.pop("mem_used_mib", None)
            gpu.pop("mem_total_mib", None)
        gpus.append(gpu)
    if gpus:
        out["gpus"] = gpus
    if not any(k in out for k in ("mem", "disk", "load", "ncpu")) and out.get("cpu") is None:
        return {"state": "probe_failed", "detail": MSG.message("hosts.unrecognized_output")}
    return out


def parse_local_stats(sysctls: str, df_out: str, pressure_out: str) -> dict[str, Any]:
    """Parse `sysctl -n hw.ncpu hw.memsize vm.loadavg`, `df -P -k /` and `memory_pressure` output."""
    out: dict[str, Any] = {"state": "ok"}
    lines = (sysctls or "").splitlines()
    if len(lines) >= 3:
        try:
            out["ncpu"] = int(lines[0])
            total_kb = int(lines[1]) // 1024
            out["load"] = [float(x) for x in lines[2].strip().strip("{}").split()[:3]]
        except (ValueError, IndexError):
            total_kb = None
        free = re.search(r"free percentage:\s*(\d+)%", pressure_out or "")
        if free and total_kb:
            free_kb = total_kb * int(free.group(1)) / 100.0
            out["mem"] = {"used_kb": int(total_kb - free_kb), "total_kb": total_kb}
    if df_out:
        parts = df_out.strip().splitlines()[-1].split()
        if len(parts) >= 4:
            try:
                out["disk"] = {"used_kb": int(parts[2]), "total_kb": int(parts[1])}
            except ValueError:
                pass
    return out


def cpu_busy(a: Sequence[int] | None, b: Sequence[int] | None) -> float | None:
    """Busy percent between two Mach CPU tick samples [user, system, idle, nice]; None when unknown."""
    if not a or not b or len(a) < 4 or len(b) < 4:
        return None
    d = [y - x for x, y in zip(a, b, strict=False)]
    total = sum(d)
    if total <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (total - d[2]) / total)), 1)


def parse_ioreg_gpu(out: str) -> dict[str, Any] | None:
    """Extract Apple GPU utilization and in-use bytes from `ioreg -c AGXAccelerator` output."""
    if not out:
        return None
    util = re.search(r'"Device Utilization %"=(\d+)', out)
    used = re.search(r'"In use system memory"=(\d+)', out)
    if not util and not used:
        return None
    gpu: dict[str, Any] = {"name": "Apple GPU"}
    if util:
        gpu["util"] = int(util.group(1))
    if used:
        gpu["mem_used_bytes"] = int(used.group(1))
    return gpu


class _HostCpuLoadInfo(ctypes.Structure):
    _fields_ = [("cpu_ticks", ctypes.c_uint * _CPU_STATE_MAX)]


def mach_cpu_ticks() -> list[int] | None:
    """Return system-wide cumulative CPU ticks via `host_statistics`, or None when unavailable."""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.mach_host_self.restype = ctypes.c_uint
        info = _HostCpuLoadInfo()
        count = ctypes.c_uint(_CPU_STATE_MAX)
        if libc.host_statistics(libc.mach_host_self(), _HOST_CPU_LOAD_INFO, ctypes.byref(info),
                                ctypes.byref(count)) != 0:
            return None
        return list(info.cpu_ticks)
    except (OSError, AttributeError):
        return None


def _default_runner(argv: Sequence[str], stdin: bytes | None, timeout: float) -> ProcessResult:
    return run_argv(argv, timeout=timeout, input_bytes=stdin, max_output_bytes=262_144)


ColabRows = Callable[[], Awaitable[list[dict[str, Any]]]]
ColabSampler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class HostsService:
    """Inventory edits, alias resolution pre-checks and parallel single-flight sampling of every host."""

    def __init__(
        self,
        settings: HostsSettings,
        *,
        mux_dir: Path,
        hosts_file: Path | None = None,
        runner: ProbeRunner = _default_runner,
        cpu_ticks: Callable[[], list[int] | None] = mach_cpu_ticks,
        colab_rows: ColabRows | None = None,
        colab_sampler: ColabSampler | None = None,
        clock: Callable[[], float] = time.time,
        stats_ttl_s: float = 0.0,
    ) -> None:
        self._s = settings
        self._mux_dir = settings.mux_dir or mux_dir
        self._hosts_file = settings.hosts_file or hosts_file
        self._runner = runner
        self._cpu_ticks = cpu_ticks
        self._colab_rows = colab_rows
        self._colab_sampler = colab_sampler
        self._clock = clock
        self._stats = ObservedSource(lambda _key: self._sample_all(), ttl_seconds=stats_ttl_s)
        self._boot_time: int | None = None

    def set_colab_sampler(self, sampler: ColabSampler | None) -> None:
        """Attach the coroutine that samples a Colab runtime row (wired after both services exist)."""
        self._colab_sampler = sampler

    def load_hosts(self) -> list[dict[str, str]]:
        """Read the inventory; a missing or unreadable file is an empty list (the card stays usable)."""
        if self._hosts_file is None:
            return []
        try:
            doc = yaml.safe_load(self._hosts_file.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            return []
        except (OSError, ValueError, yaml.YAMLError) as exc:
            _LOG.warning("hosts inventory %s is unreadable: %s", self._hosts_file, exc)
            return []
        return clean_hosts(doc.get("hosts")) if isinstance(doc, dict) else []

    @property
    def hosts_file(self) -> Path | None:
        """Return the inventory path in effect (settings value, else the composition default)."""
        return self._hosts_file

    def save_hosts(self, hosts: list[dict[str, str]]) -> tuple[bool, str]:
        """Atomically write the inventory with its header comment after a parse-back self check."""
        if self._hosts_file is None:
            return False, "hosts file is not configured"
        body = yaml.safe_dump({"hosts": hosts}, allow_unicode=True, sort_keys=False, default_flow_style=False)
        text = _HOSTS_HEADER + body
        try:
            doc = yaml.safe_load(text)
        except (yaml.YAMLError, ValueError, RecursionError) as exc:
            return False, MSG.message("hosts.render_unparsable", exc=exc)[:200]
        if not isinstance(doc, dict) or not isinstance(doc.get("hosts"), list):
            return False, MSG.message("hosts.render_not_list")
        if len(doc["hosts"]) != len(hosts):
            return False, MSG.message("hosts.render_count")
        try:
            write_file_locked(self._hosts_file, text.encode("utf-8"), mode="atomic", file_mode=0o644)
        except (OSError, ValueError) as exc:
            return False, str(exc)[:200]
        return True, ""

    def ssh_argv(self, alias: str) -> list[str]:
        """Build the multiplexed, batch-mode ssh argv that feeds the probe script on stdin."""
        if not ALIAS_OK.match(alias):
            raise ValueError("invalid host alias")
        if not mux_dir_fits(self._mux_dir):
            raise ValueError("ssh control socket directory exceeds unix socket path limit")
        try:
            self._mux_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            pass
        return [
            self._s.ssh_bin, "-T",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self._s.connect_timeout_s}",
            "-o", "ControlMaster=auto",
            "-o", 'ControlPath="%s"' % os.path.join(self._mux_dir, "%C"),
            "-o", f"ControlPersist={self._s.mux_persist_s}",
            "--", alias, "/bin/sh", "-s",
        ]

    async def _run(self, argv: Sequence[str], stdin: bytes | None, timeout: float) -> tuple[int | None, str, str]:
        try:
            result = await asyncio.to_thread(self._runner, list(argv), stdin, timeout)
        except FileNotFoundError:
            return 127, "", MSG.message("hosts.command_missing", program=argv[0])
        if result.timed_out:
            return None, "", ""
        return (result.returncode, result.stdout.decode("utf-8", "replace"),
                result.stderr.decode("utf-8", "replace"))

    async def ssh_resolve(self, alias: str) -> tuple[str, int, bool]:
        """Return `(hostname, port, resolved)` from `ssh -G`; unresolved means no Host block rewrote the alias."""
        rc, out, _ = await self._run([self._s.ssh_bin, "-G", "--", alias], None, 5.0)
        if rc != 0:
            return "", 0, False
        host, port = "", 0
        for line in out.splitlines():
            if line.startswith("hostname ") and not host:
                host = line.split(None, 1)[1].strip()
            elif line.startswith("port ") and not port:
                try:
                    port = int(line.split(None, 1)[1])
                except ValueError:
                    pass
        return host, port, bool(host) and host != alias

    async def sample_argv(self, argv: Sequence[str]) -> dict[str, Any]:
        """Run the probe over one ssh argv and return the parsed metrics or a classified failure."""
        started = time.monotonic()
        rc, out, err = await self._run(argv, REMOTE_PROBE.encode("utf-8"), self._s.sample_timeout_s)
        ms = int((time.monotonic() - started) * 1000)
        if rc is None:
            return {"state": "timeout", "ms": ms}
        if rc != 0:
            state, detail = classify_ssh_failure(rc, err)
            return {"state": state, "detail": detail[:300], "ms": ms}
        data = parse_remote_probe(out)
        data["ms"] = ms
        if data.get("state") == "truncated":
            data["detail"] = MSG.message("hosts.missing_end")
        return data

    async def _uptime(self) -> int | None:
        if self._boot_time is None:
            rc, out, _ = await self._run(["sysctl", "-n", "kern.boottime"], None, 5.0)
            match = re.search(r"sec\s*=\s*(\d+)", out) if rc == 0 else None
            if match is None:
                return None
            self._boot_time = int(match.group(1))
        return int(self._clock() - self._boot_time)

    async def sample_local(self) -> dict[str, Any]:
        """Sample this Mac with sysctl, df, memory_pressure, ioreg and a Mach CPU tick delta."""
        started = time.monotonic()
        tick_a = self._cpu_ticks()
        (rc2, sysctls, _), (rc3, df_out, _), (rc4, mp_out, _), (rc6, gpu_out, _) = await asyncio.gather(
            self._run(["sysctl", "-n", "hw.ncpu", "hw.memsize", "vm.loadavg"], None, 5.0),
            self._run(["df", "-P", "-k", "/"], None, 5.0),
            self._run(["/usr/bin/memory_pressure"], None, 5.0),
            self._run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "AGXAccelerator"], None, 6.0),
        )
        left = 0.25 - (time.monotonic() - started)
        if left > 0:
            await asyncio.sleep(left)
        cpu = cpu_busy(tick_a, self._cpu_ticks())
        ms = int((time.monotonic() - started) * 1000)
        if rc2 is None and rc3 is None and rc4 is None:
            return {"state": "probe_failed", "detail": MSG.message("hosts.local_probe_failed"), "ms": ms}
        data = parse_local_stats(sysctls if rc2 == 0 else "", df_out if rc3 == 0 else "", mp_out if rc4 == 0 else "")
        uptime = await self._uptime()
        if uptime is not None:
            data["uptime"] = uptime
        data["cpu"] = cpu
        gpu = parse_ioreg_gpu(gpu_out) if rc6 == 0 else None
        if gpu:
            data["gpus"] = [gpu]
        data["ms"] = ms
        return data

    async def hosts_get(self, _query: Mapping[str, Any]) -> PanelReply:
        """Return the inventory with each remote alias's `ssh -G` resolution."""
        hosts = await asyncio.to_thread(self.load_hosts)
        remote = [h for h in hosts if h["alias"] != LOCAL_ALIAS]
        checks = await asyncio.gather(*(self.ssh_resolve(h["alias"]) for h in remote), return_exceptions=True)
        got = {h["alias"]: (("", 0, False) if isinstance(c, BaseException) else c)
               for h, c in zip(remote, checks, strict=True)}
        out = []
        for host in hosts:
            item: dict[str, Any] = dict(host)
            if host["alias"] == LOCAL_ALIAS:
                item.update({"local": True, "resolved": True, "hostname": "", "port": 0})
            else:
                name, port, resolved = got.get(host["alias"], ("", 0, False))
                item.update({"local": False, "resolved": resolved, "hostname": name, "port": port})
            out.append(item)
        return ok({"hosts": out})

    async def hosts_save(self, payload: dict[str, Any]) -> PanelReply:
        """Validate `{hosts: [{alias, label}]}` with per-index errors and write the inventory."""
        items = payload.get("hosts")
        if not isinstance(items, list):
            return bad_request(MSG.message("hosts.not_array"))
        if len(items) > self._s.max_hosts:
            return bad_request(MSG.message("hosts.too_many", limit=self._s.max_hosts))
        clean: list[dict[str, str]] = []
        seen: set[str] = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                return bad_request(MSG.message("hosts.item_not_object", i=index))
            alias = item.get("alias")
            if not isinstance(alias, str) or not ALIAS_OK.match(alias):
                return bad_request(MSG.message("hosts.bad_alias", i=index))
            if alias in seen:
                return bad_request(MSG.message("hosts.duplicate_alias", i=index, alias=alias))
            seen.add(alias)
            label = item.get("label")
            clean.append({"alias": alias, "label": (label if isinstance(label, str) else "")[:64]})
        if self._hosts_file is None:
            return fail(503, "not_configured", "hosts file is not configured")
        try:
            good, detail = await asyncio.to_thread(self.save_hosts, clean)
        except Exception as exc:  # noqa: BLE001 - any writer failure becomes a write_failed reply
            return fail(500, "write_failed", str(exc)[:200])
        if not good:
            return fail(500, "write_failed", detail)
        self._stats.invalidate()
        return ok({"ok": True, "count": len(clean)})

    async def _sample_remote(self, alias: str) -> dict[str, Any]:
        return await self.sample_argv(self.ssh_argv(alias))

    def _format_sample_row(self, host: Mapping[str, Any], data: Any) -> dict[str, Any]:
        if isinstance(data, BaseException):
            _LOG.warning("sampling host %s raised: %s", host["alias"], data)
            data = {"state": "failed", "detail": str(data)[:200]}
        item: dict[str, Any] = {"alias": host["alias"], "label": host["label"]}
        if host.get("colab"):
            item.update({"dynamic": "colab", "slot": host["slot"], "session": host["session"],
                         "endpoint": host["endpoint"]})
        item.update(data)
        return item

    def _sample_row(self, host: Mapping[str, Any]) -> Awaitable[dict[str, Any]]:
        if host.get("colab") and self._colab_sampler is not None:
            return self._colab_sampler(dict(host))
        if host["alias"] == LOCAL_ALIAS:
            return self.sample_local()
        return self._sample_remote(host["alias"])

    async def _sample_static_hosts(self) -> list[dict[str, Any]]:
        hosts: list[dict[str, Any]] = list(await asyncio.to_thread(self.load_hosts))
        if not hosts:
            return []
        results = await asyncio.gather(*(self._sample_row(host) for host in hosts), return_exceptions=True)
        return [self._format_sample_row(host, data) for host, data in zip(hosts, results, strict=True)]

    async def _sample_colab_hosts(self) -> list[dict[str, Any]]:
        if self._colab_rows is None:
            return []
        colab = await self._colab_rows()
        if not colab:
            return []
        results = await asyncio.gather(*(self._sample_row(host) for host in colab), return_exceptions=True)
        return [self._format_sample_row(host, data) for host, data in zip(colab, results, strict=True)]

    async def _sample_all(self) -> dict[str, Any]:
        static_out, colab_out = await asyncio.gather(self._sample_static_hosts(), self._sample_colab_hosts())
        return {"t": self._clock(), "hosts": static_out + colab_out}

    async def stats(self, query: Mapping[str, Any]) -> PanelReply:
        """Sample every host in parallel; concurrent callers share one in-flight sampling run."""
        fresh = _query_flag(query, "fresh") or _query_flag(query, "force")
        return ok((await self._stats.get(force=fresh)).value)


def _query_flag(query: Mapping[str, Any], name: str) -> bool:
    raw = query.get(name)
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    return str(raw or "").strip().lower() in ("1", "true", "yes")
