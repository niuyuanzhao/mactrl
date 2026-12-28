"""Catch accidental references to the Canvas token store in Bash and Monitor.

This is a text check, not a sandbox. It never expands globs on disk or stats paths.
A matching glob must name part of the store, or be rooted at its literal parent.
Exact references are blocked even in metadata commands and embedded text: the hook
can't tell which strings are inert data and which will be evaluated by another tool.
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
    "Canvas token guard: blocked this path or pattern: {trigger!r}. "
    "Keep the private store out of shell commands. Use canvas-api or the canvas MCP tools instead."
)

_TOOLS = ("Bash", "Monitor")
_PROTECTED_TAIL = (".config", "canvas-api")
_LEGACY_NAME = "canvas_token.txt"
_FIRMLINK = ("system", "volumes", "data")  # /System/Volumes/Data/Users/... names the same file
_BLOCK = re.compile(r"(?<![\w.-])(?:\.config/canvas-api|canvas-api/(?:token|config\.json)|canvas_token\.txt)(?![\w.-])")
_GLOB = re.compile(r"[*?]+|\[[^\]]*\]?")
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


def _spells(comp: str, name: str, length: int) -> bool:
    return any(any(name[i:i + length] in run for i in range(len(name) - length + 1))
               for run in _GLOB.split(comp))


def _comp_match(name: str, comp: str) -> bool:
    return fnmatch.fnmatchcase(name, comp.replace("[^", "[!"))


def _covers(pat: list[str], prot: list[str]) -> str | None:
    """Match a store path; a globstar can reach ancestors but cannot name the store."""
    def go(i: int, j: int) -> str | None:
        if i == len(pat):
            return None
        comp = pat[i]
        if len(comp) >= 2 and not comp.strip("*"):
            return go(i + 1, j) or (go(i, j + 1) if j < len(prot) - 1 else None)
        if not _comp_match(prot[j], comp):
            return None
        if j < len(prot) - 1:
            return go(i + 1, j + 1)
        # "canvas" alone is ambiguous; "canvas*/token" points at the store.
        if not _spells(comp, prot[j], 3):
            return None
        if _spells(comp, "s-api", 2):
            return comp
        if len(pat) > i + 1 and pat[i + 1] == "token":
            return f"{comp}/token"
        return None

    return go(0, 0)


class _Guard:
    def __init__(self, homes: list[str]) -> None:
        self.prots: list[list[str]] = []
        for home in homes:
            base = _components(home.lower()) + list(_PROTECTED_TAIL)
            self.prots += [base, list(_FIRMLINK) + base]

    def abs_hit(self, path: str, base: str = "") -> str | None:
        comps = _components(base + "/" + path)
        for prot in self.prots:
            parent = len(prot) - 1
            if len(comps) > parent and comps[:parent] == prot[:-1] and _comp_match(prot[-1], comps[parent]):
                if base and _components(base)[:parent + 1] == prot:
                    return "token" if path == "token" else ".config/canvas-api (working directory)"
                return f".config/{comps[parent]}"
            if hit := _covers(comps, prot):
                return hit
        return None

    def rel_hit(self, path: str) -> str | None:
        comps = _components(path)
        for prot in self.prots:
            for i in range(len(prot)):
                if hit := _covers(comps, prot[i:]):
                    return hit
        return None

    @staticmethod
    def legacy_hit(path: str) -> str | None:
        for comp in path.split("/"):
            if _comp_match(_LEGACY_NAME, comp) and _spells(comp, "canvas_token", 6) and _spells(comp, "_token", 3):
                return comp
        return None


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


def _command_trigger(command: str, cwd: object) -> str | None:
    if match := _BLOCK.search(command):
        return match.group()
    homes = _homes()
    guard = _Guard(homes)
    texts = _normalise(command, homes[0])
    bases = _bases(cwd, _words(texts[0], False), homes[0])
    seen: set[tuple[str, bool]] = set()
    for text in texts:
        if match := _BLOCK.search(text):
            return match.group()
        for zsh_groups in (False, True):
            for word, cmd_pos in _words(text, zsh_groups):
                if (word, cmd_pos) in seen:
                    continue
                seen.add((word, cmd_pos))
                for alt in _brace_expand(word):
                    if hit := guard.legacy_hit(alt):
                        return hit
                    if alt.startswith("/"):
                        if hit := guard.abs_hit(alt):
                            return hit
                        continue
                    if "/" in alt and (hit := guard.rel_hit(alt)):
                        return hit
                    if cmd_pos and "/" not in alt:
                        continue
                    for base in bases:
                        if hit := guard.abs_hit(alt, base):
                            return hit
    return None


def command_reaches_token(command: str, cwd: object = None) -> bool:
    """Decide from text alone whether a shell command points at the Canvas token store."""
    return _command_trigger(command, cwd) is not None


def decide(payload: Any) -> dict[str, Any] | None:
    """Return the PreToolUse deny decision for a hook payload, or None to defer to native permissions."""
    if not isinstance(payload, dict) or payload.get("tool_name") not in _TOOLS:
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not (trigger := _command_trigger(command, payload.get("cwd"))):
        return None
    # A bracket expression can contain arbitrary text. Never echo it or the full command.
    trigger = re.sub(r"\[[^\]]{4,}\]", "[…]", trigger)[:80]
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": DENY_REASON.format(trigger=trigger)}}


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
