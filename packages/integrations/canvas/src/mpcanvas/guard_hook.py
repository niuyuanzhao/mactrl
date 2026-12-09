"""Claude Code PreToolUse guard for Bash / Monitor: keep the Canvas token file out of command output.

Run as ``python -m mpcanvas.guard_hook`` with the hook JSON on stdin. Only when a shell command
(Bash and Monitor both carry one in ``tool_input.command``) could reach the managed token
directory ``~/.config/canvas-api`` (the directory itself or anything under it) or the retired
``canvas_token.txt`` does it print a deny decision. Everything else prints nothing, so Claude
Code falls back to its normal permission flow; any parsing error also prints nothing (fail to
the native flow, never to allow).

"Could reach" is decided on the command text alone; the filesystem is never touched (no glob
expansion, no stat). The text is first normalised the way the shell would see it: ``$'..'``
decoded, quotes and backslash escapes dropped, ``~`` / ``~user`` / ``$HOME`` / ``${HOME}``
expanded, any other ``$VAR`` / ``${..}`` / ``$(..)`` / backticks additionally tried as a
one-component wildcard, brace and zsh ``(a|b)`` alternatives expanded, ``//`` and ``/./``
collapsed, ``..`` resolved, case folded (APFS ignores case). A glob word (``* ? [..] **``) is
denied when the glob could match the protected path. Relative words are resolved against the
hook cwd and against ``cd`` / ``pushd`` targets in the command.
"""

from __future__ import annotations

import fnmatch
import json
import os
import pwd
import re
import sys
from typing import Any, Final

HOOK_MATCHER: Final = "Bash|Monitor"
# Substring identifying our hook entry in settings: the installed shim runs `python -m mpcanvas.guard_hook`.
HOOK_MARKER: Final = "canvas-guard-hook"
LEGACY_HOOK_MARKERS: Final = ("canvas_guard_hook.py",)
DENY_PATH_RULES: Final = (
    "Read(~/.config/canvas-api/**)",
    "Edit(~/.config/canvas-api/**)",
    "Grep(~/.config/canvas-api/**)",
)
DENY_REASON: Final = (
    "This command could read the private Canvas token file. The token must never be printed, copied "
    "or placed in a command. Use canvas-api (status / get / download / write) or the canvas MCP tools instead."
)

_TOOLS = ("Bash", "Monitor")
_PROTECTED_TAIL = (".config", "canvas-api")
_LEGACY_NAME = "canvas_token.txt"
_FIRMLINK = ("system", "volumes", "data")  # /System/Volumes/Data/Users/... names the same file
_BLOCK = re.compile(r"canvas-api/(?:token|config\.json)|\.config/canvas-api|canvas_token\.txt")
_SPLIT = set(" \t\r\n;&|<>()=:`")
_CMD_RESET = set(";&|()\n`")
_MAX_ALTS = 64
_ANSI_C = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)
_ANSI_ESC = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
_UNKNOWN_EXP = re.compile(r"\$\{[^}]*\}|\$\(\([^()]*\)\)|\$\([^()]*\)|`[^`]*`|\$[a-z_][a-z0-9_]*|\$[0-9@*#?$!-]")
_TILDE = re.compile(r"(^|[\s=:(,{;|&<>])~([A-Za-z_][A-Za-z0-9_.-]*)?(?=$|[/\s;|&<>),}:])")


def _homes() -> list[str]:
    out = []
    for home in (os.environ.get("HOME"), pwd.getpwuid(os.getuid()).pw_dir):
        if home and home.startswith("/") and home not in out:
            out.append(home)
    return out


def _ansi_c(match: re.Match[str]) -> str:
    def esc(e: re.Match[str]) -> str:
        s = e.group(1)
        if s[0] in "xuU" and len(s) > 1:
            return chr(int(s[1:], 16))
        if s[0] in "01234567":
            return chr(int(s, 8) & 0xFF)
        if s[0] == "c" and len(s) == 2:
            return chr(ord(s[1]) & 0x1F)
        return _ANSI_ESC.get(s, s)

    pattern = r"\\(x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|[0-7]{1,3}|c.|.)"
    return re.sub(pattern, esc, match.group(1), flags=re.S)


def _expand_home(text: str, home: str) -> str:
    text = text.replace("${HOME}", home)
    text = re.sub(r"\$HOME(?![A-Za-z0-9_])", lambda _m: home, text)

    def tilde(m: re.Match[str]) -> str:
        if not m.group(2):
            return m.group(1) + home
        try:
            return m.group(1) + pwd.getpwnam(m.group(2)).pw_dir
        except KeyError:
            return m.group(0)

    return _TILDE.sub(tilde, text)


def _normalise(command: str, home: str) -> list[str]:
    text = _ANSI_C.sub(_ansi_c, command).replace('$"', '"')
    text = re.sub(r"\\(.)", r"\1", text.replace("\\\n", ""), flags=re.S)
    text = _expand_home(text.replace("'", "").replace('"', ""), home).lower()
    wild = text
    for _ in range(8):
        new = _UNKNOWN_EXP.sub("*", wild)
        if new == wild:
            break
        wild = new
    return [text] if wild == text else [text, wild]


def _words(text: str, zsh_groups: bool) -> list[tuple[str, bool]]:
    """Split into (word, in_command_position); with zsh_groups, ``x(a|b)`` becomes ``x{a,b}``."""
    out: list[tuple[str, bool]] = []
    buf: list[str] = []
    braces = parens = 0
    cmd_pos = True
    for ch in text:
        if zsh_groups and ch == "(" and buf and buf[-1] != "$":
            parens += 1
            braces += 1
            buf.append("{")
            continue
        if parens and ch in "|)":
            if ch == ")":
                parens -= 1
                braces -= 1
            buf.append("," if ch == "|" else "}")
            continue
        if ch in _SPLIT or (ch == "," and braces <= 0):
            if buf:
                out.append(("".join(buf), cmd_pos))
                cmd_pos = False
                buf = []
            braces = parens = 0
            cmd_pos = cmd_pos or ch in _CMD_RESET
            continue
        braces += (ch == "{") - (ch == "}")
        buf.append(ch)
    if buf:
        out.append(("".join(buf), cmd_pos))
    return out


def _first_group(w: str) -> tuple[int, int, list[str] | None] | None:
    for start in (i for i, c in enumerate(w) if c == "{"):
        depth, commas = 0, []
        for i in range(start, len(w)):
            if w[i] == "{":
                depth += 1
            elif w[i] == "}":
                depth -= 1
                if depth == 0:
                    if commas:
                        bounds = [start, *commas, i]
                        return start, i, [w[a + 1:b] for a, b in zip(bounds, bounds[1:])]
                    if ".." in w[start + 1:i]:
                        return start, i, None
                    break
            elif w[i] == "," and depth == 1:
                commas.append(i)
    return None


def _brace_expand(word: str) -> list[str]:
    """Bash/zsh brace alternatives; ``{x..y}`` sequences and overflow collapse to ``*``."""
    out: list[str] = []
    todo = [word]
    while todo:
        w = todo.pop()
        grp = _first_group(w)
        if grp is None:
            out.append(w)
            continue
        start, end, parts = grp
        if parts is None or len(out) + len(todo) + len(parts) > _MAX_ALTS:
            parts = ["*"]
        todo.extend(w[:start] + p + w[end + 1:] for p in parts)
    return out


def _components(path: str) -> list[str]:
    out: list[str] = []
    for part in path.split("/"):
        if part == "..":
            if out:
                out.pop()
        elif part not in ("", "."):
            out.append(part)
    return out


def _distinctive(comp: str, name: str, min_run: int) -> bool:
    """The glob component spells out at least ``min_run`` consecutive characters of ``name`` literally."""
    for run in re.split(r"[*?]+|\[[^\]]*\]?", comp):
        if any(run[i:i + min_run] in name for i in range(len(run) - min_run + 1)):
            return True
    return False


def _comp_match(name: str, comp: str) -> bool:
    return fnmatch.fnmatchcase(name, comp.replace("[^", "[!"))


def _covers(pat: list[str], prot: list[str], strict: bool) -> bool:
    """Could some path matching ``pat`` be ``prot`` itself or lie under it?

    strict (relative words, base unknown): the component lined up with ``canvas-api`` must
    spell part of it literally, so ``*/*`` alone never counts.
    """
    def go(i: int, j: int) -> bool:
        if j == len(prot):
            return True
        if i == len(pat):
            return False
        comp, last = pat[i], j == len(prot) - 1
        if len(comp) >= 2 and set(comp) == {"*"}:
            return go(i + 1, j) or (not (strict and last) and go(i, j + 1))
        if not _comp_match(prot[j], comp):
            return False
        if strict and last and not _distinctive(comp, prot[j], 3):
            return False
        return go(i + 1, j + 1)

    return go(0, 0)


class _Guard:
    def __init__(self, homes: list[str]) -> None:
        self.prots: list[list[str]] = []
        for home in homes:
            base = _components(home.lower()) + list(_PROTECTED_TAIL)
            self.prots += [base, list(_FIRMLINK) + base]

    def abs_hit(self, path: str) -> bool:
        comps = _components(path)
        return any(_covers(comps, p, False) for p in self.prots)

    def rel_hit(self, path: str) -> bool:
        comps = _components(path)
        return any(_covers(comps, p[k:], True) for p in self.prots for k in range(len(p)))

    @staticmethod
    def legacy_hit(path: str) -> bool:
        return any(_comp_match(_LEGACY_NAME, c) and _distinctive(c, "canvas_token", 6) for c in path.split("/") if c)


def _bases(cwd: object, words: list[tuple[str, bool]], home: str) -> list[str]:
    bases = [cwd.lower()] if isinstance(cwd, str) and cwd.startswith("/") else []
    for i, (w, cmd) in enumerate(words):
        if not (cmd and w in ("cd", "pushd")):
            continue
        args = []
        for x, x_cmd in words[i + 1:]:
            if x_cmd:
                break
            args.append(x)
        target = next((a for a in args if not a.startswith("-")), home.lower())
        bases += [target] if target.startswith("/") else [b + "/" + target for b in bases]
    return bases


def command_reaches_token(command: str, cwd: object = None) -> bool:
    """Decide from text alone whether a shell command could read the Canvas token store."""
    if _BLOCK.search(command):
        return True
    homes = _homes()
    guard = _Guard(homes)
    texts = _normalise(command, homes[0])
    bases = _bases(cwd, _words(texts[0], False), homes[0])
    seen: set[tuple[str, bool]] = set()
    for text in texts:
        if _BLOCK.search(text):
            return True
        for zsh_groups in (False, True):
            for word, cmd_pos in _words(text, zsh_groups):
                if (word, cmd_pos) in seen:
                    continue
                seen.add((word, cmd_pos))
                for alt in _brace_expand(word):
                    if guard.legacy_hit(alt):
                        return True
                    if alt.startswith("/"):
                        if guard.abs_hit(alt):
                            return True
                        continue
                    if "/" in alt and guard.rel_hit(alt):
                        return True
                    if cmd_pos and "/" not in alt and not any(c in alt for c in "*?["):
                        continue  # a bare command name such as `canvas-api`
                    if any(guard.abs_hit(b + "/" + alt) for b in bases):
                        return True
    return False


def decide(payload: Any) -> dict[str, Any] | None:
    """Return the PreToolUse deny decision for a hook payload, or None to defer to native permissions."""
    if not isinstance(payload, dict) or payload.get("tool_name") not in _TOOLS:
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command_reaches_token(command, payload.get("cwd")):
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": DENY_REASON}}


def main() -> int:
    """Read one hook payload from stdin and print a deny decision only when the token could be read."""
    try:
        decision = decide(json.load(sys.stdin))
    except Exception:
        return 0
    if decision is not None:
        sys.stdout.write(json.dumps(decision, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
