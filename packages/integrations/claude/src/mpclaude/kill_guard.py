"""PreToolUse Bash guard that denies only process-kill commands with dangerous selectors.

Denied (everything else falls through to the native permission flow, including ``kill <PID>``,
``pkill -x name``, ``pkill name``, ``killall Name``, ``kill $(pgrep -x name)``,
``kill $(lsof -ti :PORT)``, ``kill "$(cat x.pid)"`` and ``kill -- -<PGID>``):

a. ``pkill -f`` in any spelling (``-f``, ``-fl``, ``-9f``, ``--full``);
b. a pkill pattern with regex metacharacters, shorter than three characters, or no pattern;
c. pkill/pgrep options after the first operand (BSD getopt stops at the first operand, so the
   remaining options become extra patterns);
d. ``killall -m``/``--regexp``, and ``-u``/``-t`` without a process name;
e. a kill target of ``-1`` (every permitted process) or ``0`` (own process group);
f. kill targets fed from a dangerous lookup (``pgrep -f``, a b/c pgrep, ``ps | grep``) through
   ``$(...)``, backticks, ``| xargs kill``, read loops, process substitution, or variables;
g. all of the above inside ``bash/sh/zsh -c``, ``eval`` and remote ``ssh`` commands.

A command that cannot be tokenized and contains a standalone kill word is denied (fail closed).
The native ``permissions.deny`` rules in :data:`DENY_RULES` cover the subset of a/d/e that a
glob can express without false positives; they still apply when hooks are skipped.

Command text is split by :mod:`mpclaude.shell_lexer`, which never evaluates anything.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from dataclasses import dataclass, field
from typing import Any

if __package__:
    from .shell_lexer import (
        ASSIGN_RE,
        ParseError,
        cmd_base,
        is_signal_spec,
        shell_dash_c,
        ssh_remote,
        statements,
        strip_redirections,
        substitutions,
        tokenize,
        unquote,
        unwrap,
    )
else:
    import importlib.util
    from pathlib import Path

    _LEXER_PATH = Path(__file__).resolve().with_name("shell_lexer.py")
    _LEXER_SPEC = importlib.util.spec_from_file_location("_mpclaude_shell_lexer", _LEXER_PATH)
    if _LEXER_SPEC is None or _LEXER_SPEC.loader is None:
        raise ImportError(f"Cannot load shell_lexer from {_LEXER_PATH}")
    _LEXER_MOD = importlib.util.module_from_spec(_LEXER_SPEC)
    _LEXER_SPEC.loader.exec_module(_LEXER_MOD)
    ASSIGN_RE = _LEXER_MOD.ASSIGN_RE
    ParseError = _LEXER_MOD.ParseError
    cmd_base = _LEXER_MOD.cmd_base
    is_signal_spec = _LEXER_MOD.is_signal_spec
    shell_dash_c = _LEXER_MOD.shell_dash_c
    ssh_remote = _LEXER_MOD.ssh_remote
    statements = _LEXER_MOD.statements
    strip_redirections = _LEXER_MOD.strip_redirections
    substitutions = _LEXER_MOD.substitutions
    tokenize = _LEXER_MOD.tokenize
    unquote = _LEXER_MOD.unquote
    unwrap = _LEXER_MOD.unwrap

HOOK_EVENT = "PreToolUse"
HOOK_MATCHER = "Bash"
HOOK_TIMEOUT = 10.0
HOOK_MARKER = "mpclaude-kill-guard"
SCRIPT_HOOK_MARKER = "kill_guard.py"
LEGACY_HOOK_MARKERS = ("kill_guard_hook.py", SCRIPT_HOOK_MARKER)

DENY_RULES = (
    "Bash(pkill -f*)",
    "Bash(pkill * -f*)",
    "Bash(killall -m *)",
    "Bash(killall * -m *)",
    "Bash(killall --regexp *)",
    "Bash(killall * --regexp *)",
    "Bash(kill * -1)",
    "Bash(kill 0 *)",
)

_KILL_WORD_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:pkill|killall|kill)(?![A-Za-z0-9_-])")
_FAST_RE = re.compile(r"kill|pgrep")
_META_RE = re.compile(r"[.*+?\[\]()|^$\\]")
_GREP_CMDS = frozenset({"grep", "egrep", "fgrep", "rg"})
_PG_ARG_OPTS = frozenset("FGPUdgtuJMNcsj")
_PG_LONG_ARG = frozenset({"--signal", "--parent", "--uid", "--euid", "--gid", "--pgroup", "--terminal",
                          "--pidfile", "--delimiter", "--session", "--group", "--ns", "--nslist"})
_KILLALL_ARG_OPTS = frozenset("utc")
_XARGS_ARG_OPTS = frozenset("EeIiJLlnPRSsad")
_READ_ARG_OPTS = frozenset({"-d", "-n", "-N", "-p", "-t", "-u"})
_VARREF_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_MAX_DEPTH = 12

# ── pkill / pgrep with BSD getopt semantics ──

def _pg_parse(args: list[str], is_pkill: bool) -> dict[str, Any]:
    opts: list[str] = []
    pats: list[str] = []
    late, full, letters, i = None, False, set(), 0
    if is_pkill and args and args[0].startswith("-") and is_signal_spec(args[0][1:]):
        i = 1
    stop = False
    while i < len(args):
        arg = args[i]
        if pats or stop:
            if pats and late is None and arg.startswith("-") and len(arg) > 1:
                late = arg
            pats.append(arg)
        elif arg == "--":
            stop = True
        elif arg.startswith("--"):
            full = full or arg == "--full"
            opts.append(arg)
            if arg in _PG_LONG_ARG and i + 1 < len(args):
                opts.append(args[i + 1])
                i += 1
        elif arg.startswith("-") and len(arg) > 1:
            opts.append(arg)
            for k in range(1, len(arg)):
                letters.add(arg[k])
                if arg[k] in _PG_ARG_OPTS:
                    if k == len(arg) - 1 and i + 1 < len(args):
                        opts.append(args[i + 1])
                        i += 1
                    break
        else:
            pats.append(arg)
        i += 1
    return {"opts": opts, "pats": pats, "late": late, "f": full or "f" in letters, "F": "F" in letters}


def _pattern_problem(parsed: dict[str, Any]) -> str | None:
    if not parsed["pats"]:
        return None if parsed["F"] else "has no pattern (it selects every process matching -u/-P and similar conditions)"
    for pattern in parsed["pats"]:
        if len(pattern) < 3:
            return f"pattern {pattern!r} is shorter than 3 characters (it matches almost anything)"
        if _META_RE.search(pattern):
            return f"pattern {pattern!r} contains regex metacharacters (it matches unexpected processes)"
    return None


def _look(parsed: dict[str, Any]) -> str:
    pats = " ".join(shlex.quote(s) for s in parsed["pats"] if not s.startswith("-")) or "<process-name>"
    return f"pgrep -l{'f' if parsed['f'] else ''} {pats}"


def _corrected(name: str, parsed: dict[str, Any]) -> str:
    """Move options written after the pattern in front of it."""
    moved, pats, it = [], [], iter(parsed["pats"])
    for arg in it:
        if arg.startswith("-") and len(arg) > 1 and pats:
            moved.append(arg)
            if arg[-1] in _PG_ARG_OPTS and len(arg) == 2:
                nxt = next(it, None)
                if nxt is not None:
                    moved.append(nxt)
        else:
            pats.append(arg)
    return " ".join([name] + [shlex.quote(x) for x in parsed["opts"] + moved + pats])


def _check_pkill(words: list[str]) -> str | None:
    parsed = _pg_parse(words[1:], True)
    if parsed["late"]:
        return (f"pkill option {parsed['late']!r} comes after the pattern: macOS pkill stops parsing options at "
                "the first operand, so every later argument becomes an extra match pattern. "
                f"Inspect with `{_corrected('pgrep -l', parsed)}` first, then `kill <PID>`.")
    if parsed["f"]:
        return ("`pkill -f` matches the whole command line and hits unrelated processes (including the shell "
                f"running this command). Inspect with `{_look(parsed)}` first, then `kill <PID>`; "
                "for an exact process name use `pkill -x <name>`.")
    problem = _pattern_problem(parsed)
    if problem:
        return (f"pkill {problem}. Inspect with `{_look(parsed)}` first, then `kill <PID>`; "
                "or use the exact process name with `pkill -x <name>`.")
    return None


def _check_pgrep(words: list[str]) -> str | None:
    parsed = _pg_parse(words[1:], False)
    if parsed["late"]:
        return (f"pgrep option {parsed['late']!r} comes after the pattern: macOS pgrep stops parsing options at "
                "the first operand, so later arguments become extra patterns and the result is wrong. "
                f"Use `{_corrected('pgrep', parsed)}`.")
    return None


def _check_killall(words: list[str]) -> str | None:
    i, names, selector, dry = 1, 0, False, False
    while i < len(words):
        arg = words[i]
        i += 1
        if arg == "--":
            names += len(words) - i
            break
        regex = arg == "--regexp"
        if (not regex and arg.startswith("-") and not arg.startswith("--") and arg != "-help"
                and not is_signal_spec(arg[1:])):
            for ch in arg[1:]:
                if ch == "m":
                    regex = True
                    break
                if ch in "ds":
                    dry = True
                if ch in _KILLALL_ARG_OPTS:
                    if ch == "c":
                        names += 1
                    else:
                        selector = True
                    i += 1 if arg.endswith(ch) else 0
                    break
        elif not regex and not arg.startswith("-"):
            names += 1
        if regex:
            return ("`killall -m`/`--regexp` treats the argument as a regex over process names; a single `.` "
                    "matches every process. Use the exact name `killall <name>`, or inspect with "
                    "`pgrep -l <pattern>` and then `kill <PID>`.")
    if selector and not names and not dry:
        return ("`killall -u <user>` / `-t <tty>` without a process name signals every process of that user "
                "(terminal); `killall -u <yourself>` kills all of your processes. Name the process "
                "(`killall -u <user> <name>`), or inspect with `pgrep -lu <user>` and then `kill <PID>`; "
                "to preview the selection use `killall -d ...` (prints without signalling).")
    return None


def _dangerous_pgrep(words: list[str]) -> bool:
    parsed = _pg_parse(words[1:], False)
    return bool(parsed["f"] or parsed["late"] or _pattern_problem(parsed))


# ── Dangerous lookups and the variables that carry them ──

@dataclass
class _Scope:
    tainted: dict[str, str] = field(default_factory=dict)


def _argv(seg: list[str]) -> tuple[list[str], list[str], list[str]]:
    assigns, raw = unwrap(strip_redirections(seg))
    return assigns, raw, [unquote(token) for token in raw]


def _pipe_danger(argvs: list[list[str]]) -> str | None:
    saw_ps = False
    for words in argvs:
        if not words:
            continue
        base = cmd_base(words[0])
        if base == "pgrep" and _dangerous_pgrep(words):
            return "`" + " ".join(words)[:60] + "`"
        if base == "ps":
            saw_ps = True
        elif base in _GREP_CMDS and saw_ps:
            return "`ps ... | grep ...`"
    return None


def _text_danger(text: str, depth: int) -> str | None:
    if depth > _MAX_DEPTH:
        return None
    try:
        stmts = statements(tokenize(text))
    except ParseError:
        return None
    for pipe in stmts:
        danger = _pipe_danger([_argv(seg)[2] for seg in pipe])
        if danger:
            return danger
        for seg in pipe:
            for token in seg:
                for sub in substitutions(token):
                    danger = _text_danger(sub, depth + 1)
                    if danger:
                        return danger
    return None


def _value_danger(raw: str, scope: _Scope, depth: int) -> str | None:
    for sub in substitutions(raw):
        danger = _text_danger(sub, depth + 1)
        if danger:
            return danger
    for name in _VARREF_RE.findall(raw):
        if name in scope.tainted:
            return scope.tainted[name]
    return None


def _collect_taint(stmts: list[list[list[str]]], scope: _Scope, depth: int) -> None:
    procsub = None
    for pipe in stmts:
        for seg in pipe:
            for token in seg:
                if token.startswith("<("):
                    procsub = procsub or _text_danger(token[2:-1], depth + 1)
    for _ in range(2):
        for pipe in stmts:
            argvs = [_argv(seg)[2] for seg in pipe]
            for idx, seg in enumerate(pipe):
                assigns, raw, words = _argv(seg)
                if words and cmd_base(words[0]) in ("export", "local", "declare", "typeset", "readonly"):
                    assigns = assigns + [token for token in raw[1:] if ASSIGN_RE.match(token)]
                for assignment in assigns:
                    match = ASSIGN_RE.match(assignment)
                    danger = _value_danger(match.group(2), scope, depth)
                    if danger:
                        scope.tainted[match.group(1)] = danger
                unquoted = [unquote(token) for token in seg]
                if len(unquoted) >= 3 and unquoted[0] == "for" and unquoted[2] == "in":
                    for token in seg[3:]:
                        danger = _value_danger(token, scope, depth)
                        if danger:
                            scope.tainted[unquoted[1]] = danger
                            break
                if words and cmd_base(words[0]) in ("read", "mapfile", "readarray"):
                    danger = _pipe_danger(argvs[:idx]) or procsub
                    if danger:
                        names, j = [], 1
                        while j < len(words):
                            if words[j] in _READ_ARG_OPTS:
                                j += 2
                                continue
                            if words[j] == "-a" and j + 1 < len(words):
                                names.append(words[j + 1])
                                j += 2
                                continue
                            if not words[j].startswith("-"):
                                names.append(words[j])
                            j += 1
                        default = ["MAPFILE"] if cmd_base(words[0]) != "read" else ["REPLY"]
                        for name in names or default:
                            scope.tainted[name] = danger


def _feed_reason(danger: str) -> str:
    return (f"kill targets come from {danger}: pgrep -f, broad patterns and ps|grep select processes by whole "
            "command line or regex and pick up unrelated processes (ps|grep also matches grep itself). Run "
            "`pgrep -lf <pattern>` on its own first, then `kill <PID>`; or use the exact name "
            "`kill $(pgrep -x <name>)`.")


def _check_kill(raw: list[str], words: list[str], scope: _Scope, depth: int) -> str | None:
    i, n = 1, len(words)
    if n > 1 and words[1] in ("-l", "-L", "--list"):
        return None
    while i < n:
        arg = words[i]
        if arg == "--":
            i += 1
            break
        if arg in ("-s", "-n"):
            i += 2
            continue
        if i == 1 and arg.startswith("-") and len(arg) > 1:
            i += 1
        break
    for j in range(i, n):
        target, original = words[j], raw[j]
        if target == "-1":
            return "`kill -1` signals every process you may signal. Use `kill <PID>`."
        if re.fullmatch(r"-?0+", target):
            return ("`kill 0` signals the current process group (including the shell running this command and "
                    "its parents). Use `kill <PID>`.")
        danger = _value_danger(original, scope, depth)
        if danger:
            return _feed_reason(danger)
    return None


def _xargs_utility(words: list[str]) -> list[str]:
    i = 1
    while i < len(words):
        arg = words[i]
        if arg == "--":
            i += 1
            break
        if arg.startswith("--"):
            i += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            i += 2 if (len(arg) == 2 and arg[1] in _XARGS_ARG_OPTS) else 1
            continue
        break
    return words[i:]


def _check_argv(raw: list[str], words: list[str], scope: _Scope, depth: int, upstream: str | None) -> str | None:
    if not words:
        return None
    base = cmd_base(words[0])
    if base == "pkill":
        return _check_pkill(words)
    if base == "pgrep":
        return _check_pgrep(words)
    if base == "killall":
        return _check_killall(words)
    if base == "kill":
        return _check_kill(raw, words, scope, depth)
    if base == "xargs":
        util = _xargs_utility(words)
        if util:
            util_base = cmd_base(util[0])
            script = shell_dash_c(util)
            if upstream and (util_base == "kill" or (script is not None and _KILL_WORD_RE.search(script))):
                return _feed_reason(upstream)
            return _check_argv(raw[len(words) - len(util):], util, scope, depth, None)
        return None
    inner = shell_dash_c(words)
    if inner is None and base == "ssh":
        inner = ssh_remote(words)
    if inner is not None:
        return check_command(inner, depth + 1)
    if base == "eval" and len(words) > 1:
        return check_command(" ".join(words[1:]), depth + 1, scope)
    return None


def check_command(command: str, depth: int = 0, scope: _Scope | None = None) -> str | None:
    """Return None to fall through to native permissions, or the deny reason."""
    if not command or not command.strip() or not _FAST_RE.search(command):
        return None
    if depth > _MAX_DEPTH:
        return ("The kill command is nested too deeply in shells to verify. Split it into simple commands and "
                "use `kill <PID>`." if _KILL_WORD_RE.search(command) else None)
    try:
        stmts = statements(tokenize(command))
    except ParseError:
        if _KILL_WORD_RE.search(command):
            return ("The command contains kill/pkill/killall but the guard cannot parse it (unbalanced quotes or "
                    "parentheses), so it is denied. Fix the syntax or use a simple `kill <PID>`.")
        return None
    scope = _Scope(dict(scope.tainted) if scope else {})
    _collect_taint(stmts, scope, depth)
    for pipe in stmts:
        argvs: list[list[str]] = []
        for seg in pipe:
            _assigns, raw, words = _argv(seg)
            reason = _check_argv(raw, words, scope, depth, _pipe_danger(argvs))
            if reason:
                return reason
            argvs.append(words)
            for token in seg:
                for sub in substitutions(token):
                    reason = check_command(sub, depth + 1, scope)
                    if reason:
                        return reason
    return None


def evaluate_event(data: object) -> dict[str, Any] | None:
    """Map a PreToolUse payload to a deny envelope, or None to stay silent."""
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return None
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    try:
        reason = check_command(command)
    except Exception:
        reason = ("The guard failed internally and the command contains kill/pkill/killall, so it is denied. "
                  "Retry with a simple `kill <PID>`." if _KILL_WORD_RE.search(command) else None)
    if not reason:
        return None
    return {"hookSpecificOutput": {"hookEventName": HOOK_EVENT, "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def main() -> int:
    """Hook entry point: JSON payload on stdin, deny envelope (or nothing) on stdout, exit 0."""
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    decision = evaluate_event(data)
    if decision is not None:
        sys.stdout.write(json.dumps(decision, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
