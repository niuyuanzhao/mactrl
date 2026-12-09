"""Upgrade a yolonot ``ask`` to ``allow`` for single remote commands aimed at operator-trusted hosts.

The layer runs after yolonot and only relaxes ``ask``; ``allow`` and ``deny`` pass
through untouched, so it can never be looser than yolonot about what yolonot rejects.
A command is upgraded only when all of these hold on the whole command line:

1. it mentions a trusted marker (host patterns or path patterns from operator config);
2. it contains no destructive, privilege or sensitive-path verb;
3. no literal ssh/scp/rsync target is outside the trusted host patterns
   (variable targets cannot be resolved and are skipped);
4. the raw text has no shell control or substitution operator (``; | & < >``,
   backtick, ``$(``, newline);
5. it does not both fetch from the network and execute inside inline interpreter code;
6. it has at least one ssh/scp/rsync target and every host marker sits on a target.

Anything uncertain returns ``None`` (keep yolonot's verdict).
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

SHELL_TOOLS = frozenset({"Bash", "Monitor"})
_CONTROL_RE = re.compile(r"[;|&<>`\n\r]|\$\(")
_FETCH_RE = re.compile(
    r"\burllib\b|\burlopen\b|\brequests\.(?:get|post)\b|\bhttpx\b|\bcurl\b|\bwget\b|/dev/(?:tcp|udp)/")
_EXEC_RE = re.compile(r"\b(?:exec|eval|python\d*(?:\.\d+)?|node|perl|ruby|bash|sh|zsh)\b")
DANGER_PATTERNS = (
    r"\brm\b",
    r"\b(?:kill|pkill|killall)\b",
    r"\b(?:systemctl|service|reboot|shutdown|halt|poweroff|init)\b",
    r"\b(?:mkfs|fdisk|parted)\b|\bdd\s+if=",
    r"\bsudo\b|\bdoas\b|\bsu\s+-",
    r"\.ssh/|authorized_keys|id_[re]sa|/etc/|\.aws/|\.netrc",
    r"\b(?:shred|truncate)\b",
)
_DANGER_RE = re.compile("|".join(DANGER_PATTERNS))
_TARGET_RE = re.compile(
    r"\bssh\s+(?P<sopts>(?:-\S+(?:\s+[^-\s]\S*)?\s+)*)(?P<shost>[^\s;|&]+)"
    r"|\b(?:scp|rsync)\s+(?P<copts>(?:-\S+(?:\s+[^-\s]\S*)?\s+)*)"
    r"(?:\S+\s+)*?(?P<chost>[A-Za-z0-9_.-]+):"
)
_NEVER = re.compile(r"(?!x)x")


def _target_spans(command: str) -> Iterator[tuple[str, int, int]]:
    for match in _TARGET_RE.finditer(command):
        name = "shost" if match.group("shost") is not None else "chost"
        start, end = match.span(name)
        raw = (match.group(name) or "").split("@")[-1].strip("'\"")
        if raw and not raw.startswith("-"):
            yield raw, start, end


class TrustedRemotePolicy:
    """Operator-configured trusted host and path markers (regular expressions)."""

    def __init__(self, host_patterns: Sequence[str] = (), path_patterns: Sequence[str] = ()) -> None:
        self.host_patterns = tuple(host_patterns)
        self.path_patterns = tuple(path_patterns)
        self._host_re = re.compile("|".join(self.host_patterns)) if self.host_patterns else _NEVER
        markers = self.host_patterns + self.path_patterns
        self._trusted_re = re.compile("|".join(markers)) if markers else _NEVER

    @property
    def configured(self) -> bool:
        """True when at least one marker is configured."""
        return bool(self.host_patterns or self.path_patterns)

    def decide(self, tool_name: str, command: str) -> tuple[bool, str] | None:
        """``(True, reason)`` when the command may be upgraded to allow, else ``None``."""
        if tool_name not in SHELL_TOOLS or not isinstance(command, str) or not command.strip():
            return None
        if _CONTROL_RE.search(command):
            return None
        cmd = " ".join(command.split())
        if not self._trusted_re.search(cmd) or _DANGER_RE.search(cmd):
            return None
        if _FETCH_RE.search(cmd) and _EXEC_RE.search(cmd):
            return None
        spans = list(_target_spans(cmd))
        if any("$" not in host and not self._trusted_re.search(host) for host, _, _ in spans):
            return None
        if not spans:
            return None
        if not all(any(start <= m.start() and m.end() <= end for _, start, end in spans)
                   for m in self._host_re.finditer(cmd)):
            return None
        return True, f"trusted remote host, no delete/kill/privilege/sensitive-path write ({cmd[:60]})"
