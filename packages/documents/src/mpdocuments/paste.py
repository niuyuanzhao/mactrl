"""Phone image paste: lend a PNG to the macOS pasteboard via the pbimage helper, then send Ctrl+V.

The helper declares the image lazily and reports PARKED, READ, RESTORED, or TIMEOUT on stdout, so the
previous pasteboard is restored exactly when the terminal application has read the image.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib import resources
import os
from pathlib import Path
import selectors
import signal
import subprocess
import tempfile
from tempfile import TemporaryDirectory
import time

from mpcore.fs import sha256_hex
from mpcore.process import run_argv
from mpdocuments._artifacts import _Runner
from mpdocuments.catalog import message
from mpdocuments.live_ops import LiveOpError

MAX_IMAGE_BYTES = 20 * 1024 * 1024
PARK_TIMEOUT_S = 15.0
FINAL_TIMEOUT_S = 25.0
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_FINAL_EVENTS = frozenset({"RESTORED", "TIMEOUT"})


def _helper_source() -> bytes:
    """Return the packaged pbimage Swift source."""
    return resources.files("mpdocuments").joinpath("assets", "pbimage.swift").read_bytes()


def _to_png(data: bytes, *, runner: _Runner = run_argv) -> bytes:
    """Convert image bytes (JPEG, HEIC, GIF, TIFF) to PNG with sips; PNG input and conversion failures pass through."""
    if data[:8] == _PNG_MAGIC:
        return data
    with TemporaryDirectory(prefix="mppaste-") as scratch:
        work = Path(scratch).resolve()
        (work / "input.img").write_bytes(data)
        result = runner(["sips", "-s", "format", "png", str(work / "input.img"), "--out", str(work / "image.png")],
                        cwd=work, timeout=30.0)
        out = work / "image.png"
        if result.returncode == 0 and not result.timed_out and out.is_file():
            converted = out.read_bytes()
            if converted[:8] == _PNG_MAGIC:
                return converted
    return data


def _read_line(proc: subprocess.Popen[bytes], deadline: float) -> str | None:
    """Read one stdout line before the monotonic deadline; None on timeout or end of stream."""
    assert proc.stdout is not None
    buf = bytearray()
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not sel.select(remaining):
                return None
            chunk = os.read(proc.stdout.fileno(), 1)
            if not chunk:
                return buf.decode("utf-8", "replace").strip() or None
            if chunk == b"\n":
                return buf.decode("utf-8", "replace").strip()
            buf.extend(chunk)


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # The group is gone or only an exited (zombie) leader remains; reaping below finishes it.
            pass
    proc.wait(timeout=5.0)


@dataclass
class ParkedImage:
    """A running helper whose image is declared on the pasteboard and awaits a reader."""

    proc: subprocess.Popen[bytes]
    tmp: Path
    events: list[str] = field(default_factory=list)

    def wait(self, *, timeout: float = FINAL_TIMEOUT_S) -> str:
        """Wait for RESTORED or TIMEOUT (bounded), then reap the helper and delete the staged PNG."""
        last = ""
        try:
            deadline = time.monotonic() + timeout
            while True:
                line = _read_line(self.proc, deadline)
                if line is None:
                    break
                if line:
                    last = line
                    self.events.append(line)
                if line in _FINAL_EVENTS:
                    break
        finally:
            self.abort()
        return last or "UNKNOWN"

    def abort(self) -> None:
        """Kill the helper's process group and remove the staged PNG."""
        try:
            _kill_group(self.proc)
        finally:
            if self.proc.stdout is not None:
                self.proc.stdout.close()
            self.tmp.unlink(missing_ok=True)


_PREBUILT_HELPER_PATHS = (
    Path(__file__).resolve().parents[1] / "bin" / "pbimage",
    Path("/opt/homebrew/opt/macos-platform-documents/libexec/bin/pbimage"),
)


def _discover_prebuilt_helper(candidates: tuple[Path, ...] = _PREBUILT_HELPER_PATHS) -> Path | None:
    """Locate a prebuilt pbimage helper shipped next to the package or in the Homebrew opt prefix."""
    for candidate in candidates:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


class ClipboardImagePaster:
    """Compile (once per source digest) and drive the pbimage helper for terminal image paste."""

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        helper: Path | str | None = None,
        swiftc: str = "swiftc",
        runner: _Runner = run_argv,
        prebuilt_candidates: tuple[Path, ...] | None = None,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._helper = Path(helper) if helper is not None else None
        self._swiftc = swiftc
        self._runner = runner
        self._prebuilt_candidates = _PREBUILT_HELPER_PATHS if prebuilt_candidates is None else prebuilt_candidates

    def helper_path(self) -> Path:
        """Return the helper executable, preferring explicit or prebuilt binaries before compiling into cache."""
        if self._helper is not None:
            if not os.access(self._helper, os.X_OK):
                raise LiveOpError(500, "helper", message("paste.helper_unavailable"))
            return self._helper
        prebuilt = _discover_prebuilt_helper(self._prebuilt_candidates)
        if prebuilt is not None:
            return prebuilt
        source = _helper_source()
        bin_dir = self._cache_dir / "bin"
        target = bin_dir / f"pbimage-{sha256_hex(source)[:12]}"
        if os.access(target, os.X_OK):
            return target
        bin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with TemporaryDirectory(prefix="pbimage-", dir=bin_dir) as scratch:
            work = Path(scratch)
            (work / "pbimage.swift").write_bytes(source)
            result = self._runner([self._swiftc, "-O", str(work / "pbimage.swift"), "-o", str(work / "pbimage")],
                                  cwd=work, timeout=180.0)
            if result.timed_out or result.returncode != 0 or not (work / "pbimage").is_file():
                raise LiveOpError(500, "helper", message("paste.helper_unavailable"))
            os.replace(work / "pbimage", target)
        return target

    def park(self, raw: bytes, *, runner: _Runner | None = None) -> ParkedImage:
        """Convert to PNG, start the helper, and return once it reports PARKED."""
        png = _to_png(raw, runner=runner or self._runner)
        helper = self.helper_path()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(suffix=".png", dir=self._cache_dir)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(png)
            proc = subprocess.Popen(
                [str(helper), str(tmp)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                shell=False, start_new_session=True,
            )
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        parked = ParkedImage(proc, tmp)
        line = _read_line(proc, time.monotonic() + PARK_TIMEOUT_S)
        if line != "PARKED":
            parked.abort()
            raise LiveOpError(500, "helper", message("paste.park_failed", line=(line or "")[:60]))
        parked.events.append(line)
        return parked


def validate_paste(raw: bytes, *, terminal_alive: bool) -> None:
    """Apply the legacy order of checks: empty (400), too large (413), then no live terminal (409)."""
    if not raw:
        raise LiveOpError(400, "empty", "")
    if len(raw) > MAX_IMAGE_BYTES:
        raise LiveOpError(413, "too large", "")
    if not terminal_alive:
        raise LiveOpError(409, "no_terminal", message("paste.no_terminal"))
