"""Fail-closed Tier 1 / Tier 2 classification of Claude Code PermissionRequests for voice approval.

Only explicitly listed read tools, workspace edits, allowlisted read-only Bash commands, and
well-formed AskUserQuestion requests can be Tier 1; every other tool, any sensitive or out-of-root
path, and anything unclassifiable is Tier 2.
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Any

from mpvoice.messages import VoiceMessages

_TIER1_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "View", "ListAgents"})
_TIER1_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_TIER1_QUESTION_TOOLS = frozenset({"AskUserQuestion"})
_TIER1_TOOLS = _TIER1_READ_TOOLS | _TIER1_EDIT_TOOLS | _TIER1_QUESTION_TOOLS
_EXTERNAL_OR_HIGH_RISK_TOOLS = frozenset({
    "Bash",
    "Monitor",
    "PowerShell",
    "WebFetch",
    "WebSearch",
    "Agent",
    "SendMessage",
})
_SENSITIVE_ABS_PREFIXES = (
    "/.ssh/",
    "/.claude/",
    "/.config/",
    "/.aws/",
    "/.gnupg/",
    "/.kube/",
    "/etc/",
    "/usr/",
    "/bin/",
    "/sbin/",
    "/system/",
    "/library/",
    "/private/etc/",
    "/root/",
)
_SENSITIVE_PATH_TOKENS = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "authorized_keys",
    "known_hosts",
    "credential",
    "secret",
    "token",
    "password",
    "keychain",
    "cookie",
    "auth.json",
    "settings.json",
    "settings.local.json",
    "virtual-key",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
)
_SENSITIVE_SUFFIXES = (".env", ".key", ".pem", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db")
_SENSITIVE_PREFIXES = (".env.", "id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.")

def _has_dotdot_segment(raw_path: str) -> bool:
    return ".." in raw_path.replace("\\", "/").split("/")


def _path_is_sensitive(raw_path: str, workspace_root: str = "") -> bool:
    """Fail-closed check for sensitive files, system directories, traversal, or workspace escapes."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return True
    if _has_dotdot_segment(raw_path):
        return True
    try:
        expanded = os.path.expanduser(raw_path.strip())
        norm = os.path.realpath(expanded)
    except OSError:
        return True

    low = norm.replace("\\", "/").lower()
    parts = [part for part in low.split("/") if part]
    if not parts:
        return True
    if ".git" in parts or ".nosync" in low or ".ssh" in parts:
        return True

    root_real = ""
    if workspace_root:
        try:
            root_real = os.path.realpath(os.path.expanduser(workspace_root))
        except OSError:
            return True
        if norm != root_real and not norm.startswith(root_real + os.sep):
            return True

    # Check sensitive system/home prefixes outside an explicitly trusted workspace root
    # (for example pytest tmp_path under /private/var/folders/... when workspace_root is set there).
    if root_real:
        rel = os.path.relpath(norm, root_real).replace("\\", "/").lower()
        rel_check = "/" + rel.lstrip("/")
        if any(pref in rel_check + "/" for pref in _SENSITIVE_ABS_PREFIXES):
            return True
    else:
        if any(pref in low + "/" for pref in _SENSITIVE_ABS_PREFIXES):
            return True

    basename = parts[-1]
    if basename.endswith(_SENSITIVE_SUFFIXES):
        return True
    if any(basename.startswith(pre) for pre in _SENSITIVE_PREFIXES) and not basename.endswith(".pub"):
        return True
    if any(tok in basename for tok in _SENSITIVE_PATH_TOKENS):
        return True
    return False


def _resolve_candidate_path(raw_path: str, cwd: str, workspace_root: str) -> str | None:
    if not raw_path or "\x00" in raw_path or _has_dotdot_segment(raw_path):
        return None
    expanded = os.path.expanduser(raw_path)
    if os.path.isabs(expanded):
        return expanded
    base = cwd or workspace_root
    if not base or not os.path.isabs(os.path.expanduser(base)) or _has_dotdot_segment(base):
        return None
    return os.path.join(os.path.expanduser(base), expanded)


# Read-only Bash allowlist: the head must be a bare command listed here and every option must be
# explicitly allowed for it (no denylist). Commands or options that can run subcommands or write
# files (env, xargs, find -exec/-fprint*, rg --pre/-z, tree -o, git -c/--output, ...) are absent.
# Fields: flags = combinable one-letter switches; value = one-letter options taking a value of a
# kind; long = valueless long options; long_value = ``--name=VALUE`` options of a kind; pos =
# positional meaning (paths, pattern_paths, none, names, any); numeric_short allows ``-20``.
_BASH_SPECS: dict[str, dict[str, Any]] = {
    "pwd": {"pos": "none"},
    "whoami": {"pos": "none"},
    "date": {"pos": "none"},
    "uptime": {"pos": "none"},
    "id": {"flags": "ugGnr", "pos": "none"},
    "df": {"flags": "hHiklmnP", "pos": "paths"},
    "which": {"flags": "as", "pos": "names"},
    "uname": {"flags": "amnprsv", "pos": "none"},
    "echo": {"pos": "any"},
    "ls": {"flags": "1@AaBbCcdeFfGghiklmnOopqRrSsTtUuvWwx", "pos": "paths"},
    "cat": {"flags": "belnstuv", "pos": "paths"},
    "head": {"flags": "qv", "value": {"n": "num", "c": "num"}, "numeric_short": True, "pos": "paths"},
    "tail": {"flags": "qvr", "value": {"n": "num", "c": "num"}, "numeric_short": True, "pos": "paths"},
    "wc": {"flags": "clmwL", "pos": "paths"},
    "stat": {"flags": "FLlnqrsx", "pos": "paths"},
    "file": {"flags": "bhiL", "pos": "paths"},
    "du": {"flags": "Aachkmgsx", "value": {"d": "num"}, "pos": "paths"},
    "tree": {"flags": "aCdDfFghinNpQrstu", "value": {"L": "num"}, "pos": "paths"},
    "grep": {
        "flags": "cEFGhHiIlLnoqrsvwx",
        "value": {"e": "pattern", "m": "num", "A": "num", "B": "num", "C": "num"},
        "long_value": {"--color": "word"},
        "pos": "pattern_paths",
    },
    "rg": {
        "flags": "aciFHIlnNoqsSuUvwx",
        "value": {"e": "pattern", "t": "word", "T": "word", "m": "num", "A": "num", "B": "num",
                  "C": "num", "M": "num", "d": "num"},
        "long": frozenset({
            "--files", "--hidden", "--no-ignore", "--count", "--line-number", "--no-heading",
            "--heading", "--ignore-case", "--smart-case", "--fixed-strings", "--word-regexp",
            "--files-with-matches", "--no-filename", "--with-filename",
        }),
        "long_value": {"--color": "word", "--type": "word", "--max-count": "num",
                       "--max-depth": "num", "--context": "num"},
        "pos": "pattern_paths",
    },
}
# git: only these subcommands and their listed options; global options are --no-pager and -C <dir in root>.
_GIT_SUB_SPECS: dict[str, dict[str, Any]] = {
    "status": {
        "flags": "sb",
        "long": frozenset({"--short", "--branch", "--porcelain", "--long"}),
        "long_value": {"--untracked-files": "word", "--porcelain": "word"},
        "pos": "paths",
    },
    "log": {
        "flags": "p",
        "value": {"n": "num"},
        "numeric_short": True,
        "long": frozenset({
            "--oneline", "--stat", "--graph", "--decorate", "--all", "--no-merges", "--reverse",
            "--name-only", "--name-status", "--shortstat", "--abbrev-commit", "--no-color", "--patch",
        }),
        "long_value": {"--format": "pattern", "--pretty": "pattern", "--since": "pattern",
                       "--until": "pattern", "--author": "pattern", "--grep": "pattern",
                       "--max-count": "num", "--decorate": "word", "--date": "word", "--color": "word"},
        "pos": "git_revs_paths",
    },
    "diff": {
        "flags": "wb",
        "value": {"U": "num"},
        "long": frozenset({
            "--stat", "--cached", "--staged", "--name-only", "--name-status", "--shortstat",
            "--numstat", "--no-color", "--patience", "--histogram", "--ignore-all-space",
            "--word-diff", "--summary", "--check",
        }),
        "long_value": {"--color": "word", "--unified": "num", "--stat": "word",
                       "--diff-filter": "word", "--word-diff": "word"},
        "pos": "git_revs_paths",
    },
    "show": {
        "flags": "s",
        "long": frozenset({"--stat", "--name-only", "--name-status", "--oneline", "--no-patch",
                           "--shortstat", "--abbrev-commit", "--no-color"}),
        "long_value": {"--format": "pattern", "--pretty": "pattern", "--color": "word"},
        "pos": "git_revs_paths",
    },
    "branch": {
        "flags": "arv",
        "long": frozenset({"--list", "--show-current", "--all", "--remotes", "--verbose", "--no-color"}),
        "pos": "none",
    },
    "rev-parse": {
        "long": frozenset({"--show-toplevel", "--abbrev-ref", "--git-dir", "--is-inside-work-tree",
                           "--short", "--verify", "--show-prefix", "--absolute-git-dir"}),
        "long_value": {"--short": "num"},
        "pos": "git_revs",
    },
    "ls-files": {
        "flags": "cdkmos",
        "long": frozenset({"--others", "--cached", "--modified", "--deleted", "--exclude-standard",
                           "--stage", "--full-name"}),
        "pos": "paths",
    },
    "blame": {"flags": "esw", "value": {"L": "word"}, "pos": "git_revs_paths"},
    "shortlog": {
        "flags": "ens",
        "long": frozenset({"--summary", "--numbered", "--email", "--all"}),
        "pos": "git_revs",
    },
}
_FIND_NOARG = frozenset({
    "-print", "-print0", "-ls", "-empty", "-prune", "-depth", "-true", "-false",
    "-o", "-or", "-a", "-and", "-not", "!", "(", ")",
})
_FIND_VALUE = {
    "-name": "pattern", "-iname": "pattern", "-path": "pattern", "-ipath": "pattern",
    "-type": "word", "-maxdepth": "num", "-mindepth": "num", "-size": "word",
    "-mtime": "word", "-mmin": "word",
}
_NUM_VALUE = re.compile(r"\d{1,9}")
_WORD_VALUE = re.compile(r"[A-Za-z0-9_.,:+-]{1,64}")
_GIT_REV = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,199}")
# Rejected anywhere (even quoted): pipes, chaining, redirection, variable or command substitution, newlines, NUL.
_DANGEROUS_SHELL_META = re.compile(r"[;&|`$<>]|\n|\r|\x00")
# Rejected outside quotes: globbing, brace expansion, subshells, comments, escapes, history and zsh extended glob.
_UNQUOTED_FORBIDDEN = frozenset("*?[]{}()#\\!^")


def _plain_shell_words(cmd: str) -> list[str] | None:
    """Split a command of plain words; None when the shell would expand, escape, or interpret anything."""
    words: list[str] = []
    cur: list[str] = []
    in_word = False
    quote = ""
    for ch in cmd:
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                cur.append(ch)
            continue
        if quote == '"':
            if ch == '"':
                quote = ""
            elif ch in "\\!":
                return None
            else:
                cur.append(ch)
            continue
        if ch in " \t":
            if in_word:
                words.append("".join(cur))
                cur, in_word = [], False
            continue
        in_word = True
        if ch in "'\"":
            quote = ch
            continue
        if ch in _UNQUOTED_FORBIDDEN:
            return None
        if ch == "=" and not cur:
            return None
        if ch == "~" and (not cur or cur[-1] in "=:"):
            return None
        cur.append(ch)
    if quote:
        return None
    if in_word:
        words.append("".join(cur))
    return words


def _value_ok(kind: str, val: str) -> bool:
    if kind == "num":
        return bool(_NUM_VALUE.fullmatch(val))
    if kind == "word":
        return bool(_WORD_VALUE.fullmatch(val))
    return kind == "pattern" and len(val) <= 200


def _parse_allowlisted_args(args: list[str], spec: dict[str, Any]) -> tuple[bool, str, list[str], set[str]]:
    """Parse options against the explicit allowlist; any unknown option fails. Returns (ok, reason, positionals, seen)."""
    flags = spec.get("flags", "")
    value_flags = spec.get("value", {})
    long_flags = spec.get("long", frozenset())
    long_value = spec.get("long_value", {})
    positionals: list[str] = []
    seen: set[str] = set()
    index = 0
    end_of_opts = False
    while index < len(args):
        arg = args[index]
        index += 1
        if end_of_opts or arg == "-" or not arg.startswith("-"):
            positionals.append(arg)
            continue
        if arg == "--":
            end_of_opts = True
            continue
        if arg.startswith("--"):
            name, eq, val = arg.partition("=")
            if eq:
                kind = long_value.get(name)
                if kind is None or not _value_ok(kind, val):
                    return False, f"option {name}= not allowed or invalid value", [], seen
            elif name not in long_flags:
                return False, f"option {name} not allowed", [], seen
            seen.add(name)
            continue
        if spec.get("numeric_short") and _NUM_VALUE.fullmatch(arg[1:]):
            continue
        letters = arg[1:]
        pos = 0
        while pos < len(letters):
            letter = letters[pos]
            kind = value_flags.get(letter)
            if kind is not None:
                val = letters[pos + 1:]
                if not val:
                    if index >= len(args):
                        return False, f"option -{letter} is missing its value", [], seen
                    val = args[index]
                    index += 1
                if not _value_ok(kind, val):
                    return False, f"option -{letter} has an invalid value", [], seen
                seen.add("-" + letter)
                break
            if letter not in flags:
                return False, f"option -{letter} not allowed", [], seen
            seen.add("-" + letter)
            pos += 1
    return True, "", positionals, seen


def _bash_path_rejected(token: str, cwd_real: str, workspace_root: str) -> str:
    if any(c in token for c in "*?[]{}") or token.startswith("~"):
        return f"path argument has glob or tilde characters ({token[:40]})"
    candidate = token if os.path.isabs(token) else os.path.join(cwd_real, token)
    if _has_dotdot_segment(token) or _path_is_sensitive(candidate, workspace_root):
        return f"path argument is sensitive or outside the workspace ({token[:40]})"
    return ""


def _git_repo_rejected(cwd_real: str, workspace_root: str) -> str:
    root_real = os.path.realpath(os.path.expanduser(workspace_root))
    cur = cwd_real
    while True:
        dot_git = os.path.join(cur, ".git")
        if os.path.lexists(dot_git):
            if not (cur == root_real or cur.startswith(root_real + os.sep)):
                return "the git repository root is outside the workspace"
            if os.path.isfile(dot_git):
                try:
                    with open(dot_git, encoding="utf-8", errors="replace") as handle:
                        first = handle.read(1024).strip()
                except OSError:
                    return "cannot read the .git pointer file"
                if not first.startswith("gitdir:"):
                    return "unrecognized .git file format"
                target = os.path.realpath(os.path.join(cur, first[len("gitdir:"):].strip().splitlines()[0].strip()))
                if target != root_real and not target.startswith(root_real + os.sep):
                    return "the .git pointer targets repository data outside the workspace"
            return ""
        parent = os.path.dirname(cur)
        if parent == cur:
            return ""
        cur = parent


def _git_positional_rejected(token: str, cwd_real: str, workspace_root: str, *, after_dashdash: bool, mode: str) -> str:
    if after_dashdash:
        if mode == "git_revs":
            return "this git subcommand takes no path arguments"
        return _bash_path_rejected(token, cwd_real, workspace_root)
    candidate = token if os.path.isabs(token) else os.path.join(cwd_real, token)
    if mode == "git_revs_paths" and os.path.lexists(candidate):
        return _bash_path_rejected(token, cwd_real, workspace_root)
    rev, colon, rel = token.partition(":")
    if not _GIT_REV.fullmatch(rev):
        return f"not a recognizable read-only revision ({token[:40]})"
    if colon:
        low = rel.lower()
        if not rel or any(tok in os.path.basename(low) for tok in _SENSITIVE_PATH_TOKENS) or _has_dotdot_segment(rel):
            return f"revision path names a sensitive file ({token[:40]})"
    return ""


def is_safe_readonly_bash(command: str, workspace_root: str, cwd: str = "") -> tuple[bool, str]:
    """Return (True, reason) only for allowlisted read-only commands whose reads stay inside the workspace."""
    cmd = (command or "").strip()
    if not workspace_root:
        return False, "no workspace root is configured"
    if not cmd or len(cmd) > 500:
        return False, "empty or overlong command"
    if _DANGEROUS_SHELL_META.search(cmd):
        return False, "pipes, redirection, substitution, or chaining"
    argv = _plain_shell_words(cmd)
    if argv is None:
        return False, "glob, brace, tilde, escape, or unbalanced quote"
    try:
        if shlex.split(cmd) != argv:
            return False, "shell parse disagreement"
    except ValueError:
        return False, "unbalanced quotes"
    if not argv:
        return False, "empty command"
    head = argv[0]
    if "/" in head:
        return False, f"command must be a bare name ({head[:40]})"
    eff_cwd = cwd or workspace_root
    if not os.path.isabs(eff_cwd) or _path_is_sensitive(eff_cwd, workspace_root):
        return False, "working directory is sensitive or outside the workspace"
    cwd_real = os.path.realpath(eff_cwd)
    if head == "git":
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            if argv[index] == "--no-pager":
                index += 1
            elif argv[index] == "-C" and index + 1 < len(argv):
                why = _bash_path_rejected(argv[index + 1], cwd_real, workspace_root)
                if why:
                    return False, f"git -C {why}"
                target = argv[index + 1]
                cwd_real = os.path.realpath(target if os.path.isabs(target) else os.path.join(cwd_real, target))
                index += 2
            else:
                return False, f"git global option {argv[index][:40]} not allowed"
        if index >= len(argv) or argv[index] not in _GIT_SUB_SPECS:
            return False, "git subcommand not allowed"
        sub = argv[index]
        why = _git_repo_rejected(cwd_real, workspace_root)
        if why:
            return False, why
        spec = _GIT_SUB_SPECS[sub]
        rest = argv[index + 1:]
        ok, why, positionals, _seen = _parse_allowlisted_args(rest, spec)
        if not ok:
            return False, f"git {sub} {why}"
        mode = spec.get("pos", "none")
        if mode == "none" and positionals:
            return False, f"git {sub} takes no positional arguments"
        before = len(positionals)
        if "--" in rest:
            before = len(_parse_allowlisted_args(rest[:rest.index("--")], spec)[2])
        for position, token in enumerate(positionals):
            if mode == "paths":
                why = _bash_path_rejected(token, cwd_real, workspace_root)
            else:
                why = _git_positional_rejected(token, cwd_real, workspace_root, after_dashdash=position >= before, mode=mode)
            if why:
                return False, f"git {sub} {why}"
        return True, f"read-only git query ({sub})"
    if head == "find":
        args = argv[1:]
        index = 0
        paths: list[str] = []
        while index < len(args) and not args[index].startswith("-") and args[index] not in ("(", ")", "!"):
            paths.append(args[index])
            index += 1
        while index < len(args):
            arg = args[index]
            if arg in _FIND_NOARG:
                index += 1
                continue
            kind = _FIND_VALUE.get(arg)
            if kind is None:
                return False, f"find expression {arg[:40]} not allowed"
            if index + 1 >= len(args) or not _value_ok(kind, args[index + 1]):
                return False, f"find {arg} is missing a valid value"
            index += 2
        for token in paths:
            why = _bash_path_rejected(token, cwd_real, workspace_root)
            if why:
                return False, why
        return True, "allowlisted read-only command (find)"
    spec = _BASH_SPECS.get(head)
    if spec is None:
        return False, f"command not on the read-only allowlist ({head[:40]})"
    mode = spec.get("pos", "paths")
    if mode == "any":
        return True, f"allowlisted read-only command ({head})"
    ok, why, positionals, seen = _parse_allowlisted_args(argv[1:], spec)
    if not ok:
        return False, f"{head} {why}"
    if mode == "none":
        return (False, f"{head} takes no positional arguments") if positionals else (True, f"allowlisted read-only command ({head})")
    if mode == "names":
        return True, f"allowlisted read-only command ({head})"
    path_args = positionals[1:] if mode == "pattern_paths" and not (seen & {"-e", "--files"}) else positionals
    for token in path_args:
        why = _bash_path_rejected(token, cwd_real, workspace_root)
        if why:
            return False, why
    return True, f"allowlisted read-only command ({head})"


def _classify_permission_tier(
    payload: dict[str, Any],
    *,
    workspace_root: str = "",
) -> tuple[int, str]:
    """Fail-closed Tier-1/Tier-2 permission classifier inspecting tool name, paths, cwd, and patterns."""
    tool_name = str(payload.get("tool_name") or "").strip()
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = str(payload.get("cwd") or "").strip()
    # Only trust the controller-configured workspace root; never let hook payloads widen it.
    effective_root = str(workspace_root or "").strip()

    if not tool_name:
        return 2, "tier2:missing_tool_name"

    if tool_name in _TIER1_QUESTION_TOOLS:
        questions = tool_input.get("questions")
        if isinstance(questions, list) and questions and all(
            isinstance(q, dict) and str(q.get("question") or "").strip() for q in questions
        ):
            return 1, "tier1:ask_user_question"
        return 2, "tier2:invalid_ask_user_question"

    if tool_name == "Bash":
        ok, why = is_safe_readonly_bash(str(tool_input.get("command") or ""), effective_root, cwd)
        return (1, f"tier1:readonly_bash:{why}") if ok else (2, f"tier2:bash:{why}")

    if tool_name.startswith("mcp__") or tool_name in _EXTERNAL_OR_HIGH_RISK_TOOLS:
        return 2, f"tier2:{tool_name}"

    if cwd and (not os.path.isabs(os.path.expanduser(cwd)) or _path_is_sensitive(cwd, effective_root)):
        return 2, f"tier2:sensitive_cwd:{tool_name}"

    if tool_name in _TIER1_READ_TOOLS:
        if tool_name == "ListAgents":
            return 1, "tier1:ListAgents"
        raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
        if raw_path:
            cand = _resolve_candidate_path(raw_path, cwd, effective_root)
            if cand is None or _path_is_sensitive(cand, effective_root):
                return 2, f"tier2:sensitive_path:{tool_name}"
        elif tool_name in ("Grep", "Glob", "LS"):
            base = cwd or effective_root
            if not base or not os.path.isabs(os.path.expanduser(base)) or _path_is_sensitive(base, effective_root):
                return 2, f"tier2:missing_or_sensitive_cwd:{tool_name}"
        else:
            return 2, f"tier2:missing_path:{tool_name}"

        glob_pat = ""
        if tool_name == "Glob":
            glob_pat = str(tool_input.get("pattern") or "")
        elif tool_name == "Grep":
            glob_pat = str(tool_input.get("glob") or "")
        if glob_pat and (glob_pat.startswith(("/", "~")) or _has_dotdot_segment(glob_pat) or "\x00" in glob_pat):
            return 2, f"tier2:sensitive_glob_pattern:{tool_name}"
        return 1, f"tier1:{tool_name}"

    if tool_name in _TIER1_EDIT_TOOLS:
        raw_path = str(
            tool_input.get("file_path")
            or tool_input.get("notebook_path")
            or tool_input.get("path")
            or ""
        ).strip()
        if not raw_path:
            return 2, f"tier2:missing_edit_path:{tool_name}"
        cand = _resolve_candidate_path(raw_path, cwd, effective_root)
        if cand is None or _path_is_sensitive(cand, effective_root):
            return 2, f"tier2:sensitive_edit_path:{tool_name}"
        return 1, f"tier1:{tool_name}"

    return 2, f"tier2:{tool_name}"


def normalize_question_answers(
    tool_input: dict[str, Any],
    answers: Any,
) -> dict[str, Any]:
    """Validate and map AskUserQuestion answers against original questions (fail-closed)."""
    if not isinstance(answers, dict) or not answers:
        raise ValueError("AskUserQuestion answers must be a non-empty mapping.")
    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("Pending AskUserQuestion is missing valid questions.")

    normalized: dict[str, Any] = {}
    for idx, q in enumerate(questions):
        if not isinstance(q, dict):
            continue
        q_text = str(q.get("question") or "").strip()
        header = str(q.get("header") or "").strip()
        if not q_text:
            continue
        if q_text in answers:
            val = answers[q_text]
        elif header and header in answers:
            val = answers[header]
        elif str(idx) in answers:
            val = answers[str(idx)]
        else:
            continue
        if val is None or (isinstance(val, str) and not val.strip()):
            raise ValueError("AskUserQuestion answer value must be non-empty.")
        normalized[q_text] = val

    if not normalized:
        raise ValueError("AskUserQuestion answers did not match any pending question.")
    return normalized


def _basename(raw: str) -> str:
    return os.path.basename(raw.rstrip("/")) if raw else ""


def classify_permission_request(
    tool_name: str,
    tool_input: Any,
    cwd: str,
    *,
    workspace_root: str,
    messages: VoiceMessages,
) -> dict[str, Any]:
    """Return {"tier", "kind", "reason", "summary"} for one PermissionRequest (fail closed to Tier 2)."""
    name = str(tool_name or "").strip()
    data = tool_input if isinstance(tool_input, dict) else {}
    tier, reason = _classify_permission_tier(
        {"tool_name": name, "tool_input": data, "cwd": cwd}, workspace_root=workspace_root,
    )
    if name in _TIER1_QUESTION_TOOLS:
        questions = data.get("questions")
        first = questions[0] if isinstance(questions, list) and questions and isinstance(questions[0], dict) else {}
        summary = str(first.get("question") or "").strip()[:140] or messages.summary_question_default
        kind = "ask_user_question" if tier == 1 else "invalid_question"
    elif name == "Bash":
        command = str(data.get("command") or "").strip()[:100]
        template = messages.summary_readonly_command if tier == 1 else messages.summary_command
        summary = template.format(command=command)
        kind = "readonly_bash" if tier == 1 else "high_risk_bash"
    elif name in _TIER1_EDIT_TOOLS:
        target = str(data.get("file_path") or data.get("notebook_path") or data.get("path") or "")
        summary = messages.summary_edit.format(name=_basename(target))
        kind = "workspace_edit" if tier == 1 else "sensitive_edit"
    elif name in _TIER1_READ_TOOLS:
        target = str(data.get("file_path") or data.get("path") or "")
        summary = messages.summary_read.format(tool=name, name=_basename(target)).strip()
        kind = "workspace_read" if tier == 1 else "sensitive_path"
    else:
        summary = messages.summary_tool.format(tool=name or "?")
        kind = "external_or_mcp" if name.startswith("mcp__") or name in _EXTERNAL_OR_HIGH_RISK_TOOLS else "unknown_tool"
    return {"tier": tier, "kind": kind, "reason": reason, "summary": summary}
