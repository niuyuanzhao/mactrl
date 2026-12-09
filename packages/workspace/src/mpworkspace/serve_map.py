"""Tailscale-serve HTTPS map: public tailnet ports to loopback-only serve entrances.

The workspace binds every surface on loopback and one extra loopback "serve entrance" per
surface (main port + 3, each sub-port proxy at its own serve offset). ``tailscale serve``
terminates TLS on the tailnet and forwards to those entrances, stamping
``Tailscale-User-Login``. Applying the map is a cutover action; the server never runs it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import os
import shutil

from mpcore.process import ProcessResult, run_argv

DEFAULT_SERVE_OFFSET = 3
_TAILSCALE_CANDIDATES = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/usr/local/bin/tailscale",
)


@dataclass(frozen=True)
class ServeMapping:
    """One ``tailscale serve --https=<public_port> http://127.0.0.1:<local_port>`` entry."""

    name: str
    public_port: int
    local_port: int

    def argv(self, tailscale_bin: str) -> list[str]:
        return [tailscale_bin, "serve", "--bg", f"--https={self.public_port}", f"http://127.0.0.1:{self.local_port}"]


def compute_serve_map(port: int, proxy_specs: Sequence[object] = (), *,
                      serve_offset: int = DEFAULT_SERVE_OFFSET) -> list[ServeMapping]:
    """Map the main port and every proxy port to its loopback serve entrance."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port must be an integer in 1..65535.")
    mappings = [ServeMapping("workspace", port, port + serve_offset)]
    for spec in proxy_specs:
        mappings.append(ServeMapping(
            str(getattr(spec, "name")), port + int(getattr(spec, "port_offset")), port + int(getattr(spec, "serve_offset")),
        ))
    seen: set[int] = set()
    for mapping in mappings:
        if not 1 <= mapping.local_port <= 65535 or not 1 <= mapping.public_port <= 65535:
            raise ValueError(f"Serve mapping {mapping.name} is out of the port range.")
        for value in (mapping.public_port, mapping.local_port):
            if value in seen:
                raise ValueError(f"Serve map reuses port {value}.")
            seen.add(value)
    return mappings


def resolve_tailscale_bin(explicit: str | None = None) -> str | None:
    """Resolve the tailscale CLI: explicit path, then PATH, then standard install locations."""
    if explicit:
        return explicit
    found = shutil.which("tailscale")
    if found:
        return found
    return next((c for c in _TAILSCALE_CANDIDATES if os.path.isfile(c) and os.access(c, os.X_OK)), None)


def apply_serve_map(
    mappings: Sequence[ServeMapping],
    tailscale_bin: str,
    *,
    runner: Callable[[Sequence[str]], ProcessResult] | None = None,
) -> list[tuple[ServeMapping, bool, str]]:
    """Run ``tailscale serve --bg`` for each mapping; return (mapping, ok, detail) per entry."""
    run = runner if runner is not None else (lambda argv: run_argv(argv, timeout=40.0))
    results: list[tuple[ServeMapping, bool, str]] = []
    for mapping in mappings:
        res = run(mapping.argv(tailscale_bin))
        ok = not res.timed_out and res.returncode == 0
        detail = "timed out" if res.timed_out else (res.stderr or res.stdout).decode("utf-8", "replace").strip()
        results.append((mapping, ok, detail))
    return results
