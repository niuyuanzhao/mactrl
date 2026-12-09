"""Narrow Bash command scanner for hook policies: words, operators, substitutions, heredocs.

It splits a command line into raw words (quoting and substitutions kept verbatim), pipelines and
statements, skips heredoc bodies as data, and extracts ``$( )``, ``<( )``, ``>( )`` and backtick
bodies. It never evaluates anything. Python's ``shlex`` cannot track substitutions or heredocs and
no vetted Bash AST library is part of the stack; incomplete syntax raises :class:`ParseError` so
callers can fail closed.
"""

from __future__ import annotations

import os
import re
import shlex

_SHELL_KEYWORDS = frozenset({
    "if", "then", "elif", "else", "fi", "do", "done", "while", "until", "case", "esac", "in",
    "time", "!", "{", "}", "coproc", "exec", "builtin", "command",
})
_WRAPPER_CMDS = frozenset({"env", "sudo", "doas", "nohup", "nice", "ionice", "stdbuf", "timeout",
                           "gtimeout", "caffeinate", "arch"})
_SHELL_NAMES = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash"})
_SSH_ARG_OPTS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?\+?=(.*)$", re.S)
_SIGNAL_NAMES = frozenset({
    "HUP", "INT", "QUIT", "ILL", "TRAP", "ABRT", "IOT", "EMT", "FPE", "KILL", "BUS", "SEGV", "SYS",
    "PIPE", "ALRM", "TERM", "URG", "STOP", "TSTP", "CONT", "CHLD", "TTIN", "TTOU", "IO", "XCPU",
    "XFSZ", "VTALRM", "PROF", "WINCH", "INFO", "USR1", "USR2", "EXIT",
})
_SIG_SPEC_RE = re.compile(r"^(?:SIG)?([A-Za-z][A-Za-z0-9]*)$", re.IGNORECASE)
_HEREDOC_TOKEN = "__KGHEREDOC__"


class ParseError(Exception):
    """The command text is syntactically incomplete for the scanner."""


def cmd_base(word: str) -> str:
    """Command name without a leading backslash or directory."""
    stripped = word.lstrip("\\")
    return os.path.basename(stripped) if "/" in stripped else stripped


def is_signal_spec(raw: str) -> bool:
    """Whether ``raw`` (without the dash) names a signal: a number or a known name, optionally SIG-prefixed."""
    if not raw:
        return False
    if raw.isdigit():
        return True
    match = _SIG_SPEC_RE.match(raw)
    return bool(match) and match.group(1).upper() in _SIGNAL_NAMES


# ── Lexing: quotes, $( ), <( ), backticks and heredoc bodies (data, skipped) ──

def _heredoc_delim(cmd: str, i: int) -> tuple[str, bool, int] | None:
    n, j, strip = len(cmd), i + 2, False
    if j < n and cmd[j] == "-":
        strip, j = True, j + 1
    while j < n and cmd[j] in " \t":
        j += 1
    out, k = [], j
    while k < n and cmd[k] not in " \t\n;&|<>()":
        c = cmd[k]
        if c in "'\"":
            end = cmd.find(c, k + 1)
            if end < 0:
                return None
            out.append(cmd[k + 1:end])
            k = end + 1
            continue
        if c == "\\" and k + 1 < n:
            out.append(cmd[k + 1])
            k += 2
            continue
        out.append(c)
        k += 1
    delim = "".join(out)
    return (delim, strip, k) if delim else None


def _skip_bodies(cmd: str, i: int, pending: list[tuple[str, bool]]) -> int:
    n = len(cmd)
    for delim, strip in pending:
        while i < n:
            j = cmd.find("\n", i)
            line = cmd[i:] if j < 0 else cmd[i:j]
            i = n if j < 0 else j + 1
            if (line.lstrip("\t") if strip else line) == delim:
                break
    return i


def _scan_backtick(cmd: str, i: int) -> int | None:
    j, n = i + 1, len(cmd)
    while j < n:
        if cmd[j] == "\\":
            j += 2
            continue
        if cmd[j] == "`":
            return j + 1
        j += 1
    return None


def _scan_dquote(cmd: str, i: int) -> int | None:
    j, n = i + 1, len(cmd)
    while j < n:
        c = cmd[j]
        if c == "\\":
            j += 2
            continue
        if c == '"':
            return j + 1
        if c == "$" and cmd.startswith("$(", j):
            end = scan_paren(cmd, j + 1)
            if end is None:
                return None
            j = end
            continue
        if c == "`":
            end = _scan_backtick(cmd, j)
            if end is None:
                return None
            j = end
            continue
        j += 1
    return None


def scan_paren(cmd: str, start: int) -> int | None:
    """``start`` points at the ``(`` of ``$(``/``<(``/``>(``; return the index after its ``)``."""
    j, n, depth, pending = start + 1, len(cmd), 1, []
    while j < n:
        c = cmd[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            end = cmd.find("'", j + 1)
            if end < 0:
                return None
            j = end + 1
            continue
        if c in "\"`":
            end = _scan_dquote(cmd, j) if c == '"' else _scan_backtick(cmd, j)
            if end is None:
                return None
            j = end
            continue
        if c == "#" and cmd[j - 1] in " \t\n;(":
            end = cmd.find("\n", j)
            j = n if end < 0 else end
            continue
        if cmd.startswith("<<", j) and not cmd.startswith("<<<", j):
            heredoc = _heredoc_delim(cmd, j)
            if heredoc:
                pending.append(heredoc[:2])
                j = heredoc[2]
                continue
        if c == "\n" and pending:
            j = _skip_bodies(cmd, j + 1, pending)
            pending = []
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def tokenize(cmd: str) -> list[str]:
    """Split into shell words and operators; words keep their raw quoting and substitutions."""
    tokens: list[str] = []
    n, i, pending = len(cmd), 0, []
    while i < n:
        c = cmd[i]
        if c in " \t\r":
            i += 1
            continue
        if cmd.startswith("\\\n", i):
            i += 2
            continue
        if c == "\n":
            tokens.append("\n")
            i += 1
            if pending:
                i = _skip_bodies(cmd, i, pending)
                pending = []
            continue
        if c == "#":
            end = cmd.find("\n", i)
            i = n if end < 0 else end
            continue
        if cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            heredoc = _heredoc_delim(cmd, i)
            if heredoc is None:
                raise ParseError("heredoc")
            pending.append(heredoc[:2])
            tokens += ["<<", _HEREDOC_TOKEN]
            i = heredoc[2]
            continue
        if cmd[i:i + 2] in ("&&", "||", "|&", ";;"):
            tokens.append(cmd[i:i + 2])
            i += 2
            continue
        if c in ";|&()":
            tokens.append(c)
            i += 1
            continue
        if c in "<>" and not cmd.startswith("(", i + 1):
            j = i + 1
            if j < n and cmd[j] in "<>&":
                j += 1
                if j < n and cmd[j] == "<":
                    j += 1
            tokens.append(cmd[i:j])
            i = j
            continue
        buf: list[str] = []
        while i < n:
            c = cmd[i]
            if c == "(" and re.fullmatch(r"[A-Za-z_]\w*\+?=", "".join(buf)):
                end = scan_paren(cmd, i)
                if end is None:
                    raise ParseError("array")
                buf.append(cmd[i:end])
                i = end
                continue
            if c in "<>" and cmd.startswith("(", i + 1):
                end = scan_paren(cmd, i + 1)
                if end is None:
                    raise ParseError("procsub")
                buf.append(cmd[i:end])
                i = end
                continue
            if c in " \t\r\n;|&()<>":
                break
            if c == "'":
                end = cmd.find("'", i + 1)
                if end < 0:
                    raise ParseError("quote")
                buf.append(cmd[i:end + 1])
                i = end + 1
                continue
            if c in "\"`":
                end = _scan_dquote(cmd, i) if c == '"' else _scan_backtick(cmd, i)
                if end is None:
                    raise ParseError("quote")
                buf.append(cmd[i:end])
                i = end
                continue
            if c == "$" and cmd.startswith("$(", i):
                end = scan_paren(cmd, i + 1)
                if end is None:
                    raise ParseError("subst")
                buf.append(cmd[i:end])
                i = end
                continue
            if c == "\\" and i + 1 < n:
                buf.append(cmd[i:i + 2])
                i += 2
                continue
            buf.append(c)
            i += 1
        tokens.append("".join(buf))
    return tokens


def unquote(raw: str) -> str:
    """Shell-unquote one raw word; return it unchanged when it is not a single word."""
    try:
        parts = shlex.split(raw, posix=True)
    except ValueError:
        return raw
    return parts[0] if len(parts) == 1 else ("" if not parts else raw)


def substitutions(raw: str) -> list[str]:
    """Bodies of every unquoted ``$( )``, ``<( )``, ``>( )`` and backtick in a raw word."""
    out: list[str] = []
    n, i, in_dq = len(raw), 0, False
    while i < n:
        c = raw[i]
        if c == "'" and not in_dq:
            end = raw.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if c == '"':
            in_dq = not in_dq
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if (c == "$" or (c in "<>" and not in_dq)) and raw.startswith("(", i + 1):
            end = scan_paren(raw, i + 1)
            if end is None:
                break
            if not (c == "$" and raw.startswith("((", i + 1)):
                out.append(raw[i + 2:end - 1])
            i = end
            continue
        if c == "`":
            end = _scan_backtick(raw, i)
            if end is None:
                break
            out.append(re.sub(r"\\([$`\\\"])", r"\1", raw[i + 1:end - 1]))
            i = end
            continue
        i += 1
    return out


def statements(tokens: list[str]) -> list[list[list[str]]]:
    """Statements, each a list of pipeline segments, each a list of raw words."""
    out: list[list[list[str]]] = []
    pipe: list[list[str]] = []
    seg: list[str] = []
    for token in tokens:
        if token in ("|", "|&"):
            if seg:
                pipe.append(seg)
            seg = []
        elif token in (";", "&&", "||", "&", "\n", ";;", "(", ")"):
            if seg:
                pipe.append(seg)
            if pipe:
                out.append(pipe)
            pipe, seg = [], []
        else:
            seg.append(token)
    if seg:
        pipe.append(seg)
    if pipe:
        out.append(pipe)
    return out


def strip_redirections(seg: list[str]) -> list[str]:
    """Drop redirection operators and their targets from one pipeline segment."""
    out, i, n = [], 0, len(seg)
    while i < n:
        token = seg[i]
        if token and token[0] in "<>" and not token.startswith(("<(", ">(")):
            i += 2 if all(c in "<>&" for c in token) else 1
            continue
        if (token.isdigit() and i + 1 < n and seg[i + 1][:1] in ("<", ">")
                and not seg[i + 1].startswith(("<(", ">("))):
            i += 3 if all(c in "<>&" for c in seg[i + 1]) else 2
            continue
        out.append(token)
        i += 1
    return out


_WRAPPER_ARG_OPTS = {
    "env": ("-u", "-C", "-S"), "sudo": ("-u", "-g", "-C", "-p", "-h", "-r", "-t", "-T", "-D"),
    "timeout": ("-s", "--signal", "-k", "--kill-after"), "nice": ("-n",), "caffeinate": ("-t", "-w"),
}


def unwrap(raw: list[str]) -> tuple[list[str], list[str]]:
    """Skip keywords, leading assignments and wrappers; return (assignments, command words)."""
    toks, assigns = list(raw), []
    while toks:
        first = unquote(toks[0])
        if first in _SHELL_KEYWORDS:
            toks = toks[1:]
            continue
        if ASSIGN_RE.match(toks[0]):
            assigns.append(toks[0])
            toks = toks[1:]
            continue
        base = cmd_base(first)
        if base not in _WRAPPER_CMDS:
            break
        arg_opts = _WRAPPER_ARG_OPTS.get("timeout" if base == "gtimeout" else base, ())
        i = 1
        while i < len(toks):
            word = unquote(toks[i])
            if word == "--":
                i += 1
                break
            if word in arg_opts:
                i += 2
                continue
            if word.startswith("-") or (base == "env" and ASSIGN_RE.match(word)):
                i += 1
                continue
            break
        if base in ("timeout", "gtimeout") and i < len(toks):
            i += 1
        toks = toks[i:]
    return assigns, toks


def shell_dash_c(words: list[str]) -> str | None:
    """Script text of ``bash/sh/zsh ... -c SCRIPT``, or None for other commands."""
    if not words or cmd_base(words[0]) not in _SHELL_NAMES:
        return None
    i = 1
    while i < len(words):
        arg = words[i]
        if arg == "--" or not arg.startswith(("-", "+")) or len(arg) < 2:
            return None
        if arg.startswith("--"):
            i += 1
            continue
        flags = arg[1:]
        if "c" in flags and arg[0] == "-" and flags.isalpha():
            return words[i + 1] if i + 1 < len(words) else None
        i += 2 if flags[-1:] in ("o", "O") else 1
    return None


def ssh_remote(words: list[str]) -> str | None:
    """Remote command of ``ssh [options] host COMMAND...``, or None when absent."""
    i = 1
    while i < len(words):
        arg = words[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or len(arg) < 2:
            break
        for k in range(1, len(arg)):
            if arg[k] in _SSH_ARG_OPTS:
                if k == len(arg) - 1:
                    i += 1
                break
        i += 1
    rest = words[i + 1:]
    return " ".join(rest) if rest else None
