"""``macctl ios-voice``: manage the VoiceCopilot iOS app (free 7-day personal-team signing).

Verbs map onto the iOS package's ``build-ios-voice.sh``, which owns the Xcode logic:
``doctor`` (default; ``status`` is an alias), ``configure``, ``open``, ``xcodegen``, ``build``,
``install`` (signed build plus device install) and ``catalyst-check``. ``--dry-run`` prints
device-touching and state-changing commands instead of running them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from pathlib import Path
import sys
from typing import Any, TextIO

from mpcore.process import ProcessResult, run_argv

SCRIPT_NAME = "build-ios-voice.sh"
IOS_DIR_ENV = "MP_IOS_PROJECT_DIR"
SOURCE_DIR_ENV = "MACTRL_SOURCE_DIR"
VERBS = ("doctor", "configure", "open", "xcodegen", "build", "install", "catalyst-check", "help")
ALIASES = {"status": "doctor", "-h": "help", "--help": "help"}
_BUILD_TIMEOUT_S = 3600.0
_OUTPUT_LIMIT = 32 * 1024 * 1024

Runner = Callable[..., ProcessResult]


def default_ios_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return the iOS package directory from ``MACTRL_SOURCE_DIR`` or the editable source tree.

    Raises ``FileNotFoundError`` when running from a non-editable wheel install where no
    sibling ``packages/ios`` tree exists.
    """
    source_env = os.environ if env is None else env
    source_dir = (source_env.get(SOURCE_DIR_ENV) or "").strip()
    if source_dir:
        candidate = Path(source_dir).expanduser() / "packages" / "ios"
        if (candidate / SCRIPT_NAME).is_file():
            return candidate
    here = Path(__file__).resolve()
    if len(here.parents) > 3:
        sibling = here.parents[3] / "ios"
        if (sibling / SCRIPT_NAME).is_file():
            return sibling
    raise FileNotFoundError(
        f"iOS project directory containing {SCRIPT_NAME!r} not found (non-editable install); "
        f"set {IOS_DIR_ENV}, {SOURCE_DIR_ENV}, or pass --ios-dir"
    )


def resolve_ios_dir(explicit: str | None, env: Mapping[str, str]) -> Path:
    """Return the iOS package directory from ``--ios-dir``, ``MP_IOS_PROJECT_DIR``, ``MACTRL_SOURCE_DIR`` or the source tree."""
    raw = explicit or env.get(IOS_DIR_ENV) or ""
    return Path(raw).expanduser() if raw else default_ios_dir(env)


def parse_ios_voice_argv(argv: Sequence[str]) -> tuple[str, list[str], bool, str | None]:
    """Split ``[verb] [--dry-run] [--ios-dir DIR] args...`` into (verb, passthrough args, dry_run, ios_dir)."""
    args = list(argv)
    dry_run = False
    ios_dir: str | None = None
    rest: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item == "--dry-run":
            dry_run = True
        elif item == "--ios-dir":
            if index + 1 >= len(args):
                raise ValueError("--ios-dir needs a value")
            ios_dir = args[index + 1]
            index += 1
        else:
            rest.append(item)
        index += 1
    verb = ALIASES.get(rest[0], rest[0]) if rest else "doctor"
    if verb not in VERBS:
        raise ValueError(f"unknown subcommand: {rest[0]} (expected {', '.join(VERBS)} or status)")
    return verb, rest[1:], dry_run, ios_dir


def macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    runner: Runner = run_argv,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run one ``macctl ios-voice`` verb; return the process exit code (2 for usage errors)."""
    del profile, name  # The iOS app has no profile state; signing values come from env or flags.
    stdout = out if out is not None else sys.stdout
    stderr = err if err is not None else sys.stderr
    environment = dict(os.environ if env is None else env)
    try:
        verb, args, dry_run, ios_dir = parse_ios_voice_argv(argv)
    except ValueError as exc:
        print(f"error: {exc}", file=stderr)
        return 2
    try:
        script = resolve_ios_dir(ios_dir, environment) / SCRIPT_NAME
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=stderr)
        return 1
    if not script.is_file():
        print(f"error: {script} not found; set {IOS_DIR_ENV} or pass --ios-dir", file=stderr)
        return 1
    if dry_run:
        environment["VOICE_DRY_RUN"] = "1"
    command = ["/bin/bash", str(script), verb, *args]
    result = runner(command, timeout=_BUILD_TIMEOUT_S, max_output_bytes=_OUTPUT_LIMIT, env=environment,
                    cwd=script.parent)
    stdout.write(result.stdout.decode("utf-8", "replace"))
    stderr.write(result.stderr.decode("utf-8", "replace"))
    if result.timed_out:
        print(f"error: {verb} exceeded {int(_BUILD_TIMEOUT_S)} s", file=stderr)
        return 1
    return result.returncode if isinstance(result.returncode, int) else 1
