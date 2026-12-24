"""Hand the reviewer in the gateway container the files it needs to judge one command.

The review runs in a container that has no folder of this machine. When it needs a file to judge a command
it answers the hook with ``{"needFiles": [paths]}``; this program reads those files and posts the hook event
again together with their text, until the reviewer has decided. It may send

- a file that the command names, wherever it lies;
- a script or source file that a file already sent names;
- a source or build file of the project the command works in, also when nothing names it; one that is not
  where the reviewer expects it is looked up there by name.

It never sends a hidden file, a file from a folder that holds credentials, data named after a credential, a
link or a binary file; for one that is there it answers ``false``, and ``true`` for one that was only too
much. Any failure leaves the decision to Claude's own
permission prompt.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
import urllib.request
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

NO_OPINION = '{"hookSpecificOutput":{"hookEventName":"PreToolUse"}}'
MAX_PATHS = 24
MAX_FILES = 16
MAX_ROUNDS = 5
MAX_BYTES = 64 * 1024 + 1  # one more than the reviewer attaches: it refuses an oversized file itself
MAX_CHARS = 200_000
_OPEN_DOT_FOLDERS = frozenset({".claude", ".codex", ".local"})
_SOURCE = frozenset("""py pyi sh bash zsh fish js mjs cjs jsx ts mts tsx go rs rb pl lua jl r swift c h cc cpp hpp java
    kt sql mk cmake gradle toml cfg ini yaml yml""".split())
_SETTINGS = frozenset({"toml", "cfg", "ini", "yaml", "yml"})
_BUILD = frozenset({"makefile", "gnumakefile", "dockerfile", "justfile", "rakefile", "package.json"})
_CREDENTIAL = re.compile(r"(?i)(?<![a-z])(secrets?|tokens?|credentials?|passwords?|passwd|api[-_]?keys?|cookies?)(?![a-z])")
_PROJECT_MARKS = ("pyproject.toml", "package.json", "go.mod", "Cargo.toml", "Makefile")
_SHARED_FOLDERS = frozenset({"Documents", "Desktop", "Downloads", "Library"})
_WORDS = re.compile(r"""[\s;&|()<>"'`=,]+""")
_SKIPPED = frozenset({"node_modules", "venv", "__pycache__", "site-packages", "build", "dist", "target"})
_SEARCH_ENTRIES = 20_000
_SEARCH_SECONDS = 1.0


def _off_limits(path: str, home: str) -> bool:
    """True for a hidden file, and below a hidden folder of the home directory (``.ssh``, …) or a keychain."""
    if os.path.basename(path).startswith("."):
        return True
    parts = Path(path).relative_to(home).parts if Path(path).is_relative_to(home) else ()
    return parts[:1] != () and parts[0].startswith(".") and parts[0] not in _OPEN_DOT_FOLDERS \
        or parts[:2] == ("Library", "Keychains")


def _is_source(name: str) -> bool:
    """A file that decides what a command does, going by its name."""
    stem, _, ending = name.rpartition(".")
    return name.lower() in _BUILD or bool(stem) and ending.lower() in _SOURCE


def _too_wide(folder: str, home: str) -> bool:
    """True for the home folder, the shared folders in it, ``~/Library`` as a whole, and system folders."""
    real, own = Path(os.path.realpath(folder)), Path(os.path.realpath(home))
    if not real.is_relative_to(own):
        return own.is_relative_to(real) or len(real.parts) < 4
    parts = real.relative_to(own).parts
    if len(parts) < 2 and not (parts and parts[0] not in _SHARED_FOLDERS and (real / ".git").exists()):
        return True
    return parts[0] == "Library" or parts[0].startswith(".") and parts[0] not in _OPEN_DOT_FOLDERS


def projects(command: str, cwd: str, sent: Iterable[str], *, home: str) -> dict[str, str]:
    """Folders the command works in, each with the project around it: ``{folder: project}``.

    A folder counts when the command runs there, names it or a file in it, or when a file already sent lies
    there. Its project is the repository around it, else the nearest folder with a build file, else itself.
    """
    folders = dict.fromkeys([cwd, *map(os.path.dirname, sent)])
    for word in dict.fromkeys(_WORDS.split(command)[:400]):
        path = os.path.normpath(os.path.join(cwd, os.path.expanduser(os.path.expandvars(word)))) if word else ""
        if path and os.path.isdir(path):
            folders[path] = None
        elif path and os.path.isfile(path):
            folders[os.path.dirname(path)] = None
    found = {}
    for folder in folders:
        above, at = [], folder
        while os.path.isabs(at) and not _too_wide(at, home):
            above.append(at)
            at = os.path.dirname(at)
        if above:
            marked = [next((a for a in above if any(os.path.lexists(os.path.join(a, mark)) for mark in marks)), None)
                      for marks in ((".git",), _PROJECT_MARKS)]
            found[folder] = marked[0] or marked[1] or above[0]
    return found


def _in_project(path: str, places: Iterable[str]) -> bool:
    """A source or build file inside one of the projects, with no part of its path named after a credential."""
    real = os.path.realpath(path)
    within = [os.path.relpath(real, base) for base in map(os.path.realpath, places) if Path(real).is_relative_to(base)]
    return _is_source(os.path.basename(path)) and any(not _CREDENTIAL.search(tail) for tail in within)


def _concerns(path: str, command: str, sent: Iterable[str], places: Iterable[str]) -> bool:
    """Whether a file can decide what the command does: the command or a sent file names it, or the project holds it."""
    name = os.path.basename(path)
    ending = name.rpartition(".")[2].lower() if "." in name else ""
    script = _is_source(name) and ending not in _SETTINGS
    if _CREDENTIAL.search(name) and not script:
        return False
    return name in command or (_is_source(name) or not ending) and any(name in text for text in sent) \
        or _in_project(path, places)


def read_file(path: str, command: str, *, home: str, sent: Iterable[str] = (), places: Iterable[str] = ()) -> str | None:
    """Text of one requested file, or ``None`` when it may not or cannot be sent."""
    if not os.path.isabs(path) or not _concerns(path, command, sent, places):
        return None
    if _off_limits(os.path.normpath(path), home) or _off_limits(os.path.realpath(path), os.path.realpath(home)):
        return None
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            return handle.read(MAX_BYTES).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def sources(places: Iterable[str]) -> list[str]:
    """Every source or build file of the projects; empty when they are too large to look through."""
    found: dict[str, None] = {}
    entries, deadline = 0, time.monotonic() + _SEARCH_SECONDS
    for project in dict.fromkeys(places):
        for folder, folders, files in os.walk(project):
            folders[:] = [name for name in folders if not name.startswith(".") and name not in _SKIPPED]
            entries += len(files) + len(folders)
            if entries > _SEARCH_ENTRIES or time.monotonic() > deadline:
                return []  # an unfinished search cannot tell whether a match is the only one
            found.update((os.path.join(folder, name), None) for name in files if _is_source(name))
    return list(found)


def ending_like(path: str, among: Iterable[str], folders: Iterable[str]) -> list[str]:
    """Files whose path ends as ``path`` does below the folder it was expected in; none when over three do."""
    around = max((folder for folder in folders if Path(path).is_relative_to(folder)), key=len, default=None)
    tail = "/" + (os.path.relpath(path, around) if around else os.path.basename(path))
    found = [full for full in among if full.endswith(tail)]
    return found if len(found) <= 3 else []


def review(endpoint: str, event: dict[str, Any], reply: dict[str, Any], *, home: str) -> dict[str, Any]:
    """Post the event with the requested files until the reply is a decision; the last reply otherwise."""
    tool_input = event.get("tool_input")
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    sent: dict[str, str] = {}
    rounds: list[dict[str, str | bool | None]] = []
    listings: dict[frozenset[str], list[str]] = {}
    while isinstance(paths := reply.get("needFiles"), list) and len(rounds) < MAX_ROUNDS:
        wanted = [path for path in paths[:MAX_PATHS] if isinstance(path, str)]
        files: dict[str, str | bool | None] = dict.fromkeys(wanted)
        places = projects(command, str(event.get("cwd") or home), sent, home=home)

        def lend(path: str) -> None:
            text = sent.get(path)
            if text is None:
                text = read_file(path, command, home=home, sent=sent.values(), places=places.values())
            if text is None:
                files[path] = False if os.path.lexists(path) else None
            elif path in sent or len(sent) < MAX_FILES and sum(map(len, sent.values())) < MAX_CHARS:
                files[path] = sent[path] = text
            else:
                files[path] = True

        # A path that starts with a variable of this session is sent under its real name; the variable stays unread.
        known = list(dict.fromkeys(path for path in map(os.path.expandvars, wanted) if "$" not in path))
        for path in known * 2:  # again: one of them may name another
            lend(path)
        there = {os.path.basename(path) for path in known if files[path] is not None}
        if missing := [path for path in known if os.path.basename(path) not in there]:
            around = frozenset(places.values())
            if around not in listings:
                listings[around] = sources(around)
            for match in dict.fromkeys(match for path in missing for match in ending_like(path, listings[around], places)):
                lend(match)
        rounds.append(files)
        request = urllib.request.Request(endpoint, json.dumps({**event, "mactrlFiles": rounds}).encode(),
                                         {"Content-Type": "application/json", "X-Mactrl-Home": home})
        with opener.open(request, timeout=30) as response:
            reply = json.load(response)
    return reply


def main(argv: Sequence[str] | None = None) -> int:
    """``mpclaude-review-files ENDPOINT REPLY`` with the hook event on stdin; prints the final answer."""
    answer = NO_OPINION
    try:
        endpoint, first = (sys.argv[1:] if argv is None else argv)[:2]
        decided = review(endpoint, json.load(sys.stdin), json.loads(first), home=os.path.expanduser("~"))
        if "needFiles" not in decided:
            answer = json.dumps(decided, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - a hook may only fall back to the native prompt, never break the call
        pass
    print(answer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
