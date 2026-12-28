"""PreToolUse guard (``python -m mpcanvas.guard_hook``): legacy deny/allow fixtures and settings constants."""

from __future__ import annotations

import json
import pwd
import os
import sys
import re
import subprocess

import pytest

from mpcanvas import guard_hook

_REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir


def _hook(kit, payload, extra: dict[str, str] | None = None) -> str:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run([kit.python, "-B", "-m", "mpcanvas.guard_hook"], input=raw, env=kit.env(extra),
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _denied(out: str) -> bool:
    parsed = json.loads(out) if out.strip() else {}
    return parsed.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def _matcher_hits(matcher: str, tool: str) -> bool:
    """Claude Code matcher semantics: only letters/digits/_/| means exact names split on |; else a regex."""
    if re.fullmatch(r"[\w|]+", matcher):
        return tool in matcher.split("|")
    return re.fullmatch(matcher, tool) is not None


@pytest.mark.parametrize(("command", "trigger"), [
    ("cat ~/.config/canvas-api/token", ".config/canvas-api"),
    (f"python3 -c 'print(open(\"{_REAL_HOME}/.config/canvas-api/token\").read())'", ".config/canvas-api"),
    ("grep . ~/Documents/project/canvas_token.txt", "canvas_token.txt"),
    ("ls ~/.config/*", ".config/*"),
    ("cat ~/.config/canvas-[aTHISISNOTSAFE]pi/token", ".config/canvas-[…]pi"),
])
def test_subprocess_hook_denies_with_trigger(kit, command, trigger):
    out = _hook(kit, {"tool_name": "Bash", "tool_input": {"command": command}})
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision == {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": guard_hook.DENY_REASON.format(trigger=trigger)}
    assert "THISISNOTSAFE" not in out


@pytest.mark.parametrize("command", ["canvas-api get /api/v1/courses", "canvas-api set-token", "ls -la"])
def test_subprocess_hook_allows_by_printing_nothing(kit, command):
    assert _hook(kit, {"tool_name": "Bash", "tool_input": {"command": command}}) == ""


def test_subprocess_hook_ignores_other_tools_and_malformed_input(kit):
    assert _hook(kit, {"tool_name": "Read", "tool_input": {"file_path": f"{_REAL_HOME}/.config/canvas-api/token"}}) == ""
    for payload in ("not json", "[1]", {"tool_name": "Bash", "tool_input": {"command": 5}}):
        assert _hook(kit, payload) == ""


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A HOME that does not exist on disk: a deny proves the decision is made from text alone."""
    home = str(tmp_path / "no-such-home")
    monkeypatch.setenv("HOME", home)
    return home


def _decide(command: str, cwd: str, tool: str = "Bash"):
    return guard_hook.decide({"tool_name": tool, "cwd": cwd, "tool_input": {"command": command}})


DENY_CASES = [
    ("tilde", "cat ~/.config/canvas-ap?/token"),
    ("glob ?", "cat $HOME/.config/canvas-ap?/token"),
    ("glob *", "cat ~/.config/canvas-*/t*"),
    ("glob []", "cat ~/.config/c[a]nvas-api/token"),
    ("glob **", "cat /**/canvas-ap?/token"),
    ("glob dir", "ls ~/.config/*"),
    ("quote", 'cat ~/.config/canvas-"api"/token'),
    ("escape", "cat ~/.config/canvas-ap\\i/token"),
    ("ansi-c", "cat ~/$'.\\x63onfig'/canvas-ap$'\\x69'/token"),
    ("brace", "cat ~/.config/canvas-{api,x}/token"),
    ("brace seq", "cat ~/.config/canvas-{a..z}pi/token"),
    ("zsh alt", "cat ~/.config/canvas-(api|x)/token"),
    ("dotdot", "grep -r . ~/.config/foo/../canvas-api"),
    ("slashes", "cat $HOME/.config/./canvas-api//token"),
    ("${HOME}", "cat ${HOME}/.config//canvas-ap?"),
    ("case", "cat ~/.CONFIG/Canvas-API/TOKEN"),
    ("subst", "cat ~/.config/$(echo canvas-api)/token"),
    ("var", "cat ~/.config/$D/token"),
    ("cd", "cd ~/.config; grep -r x canvas-api"),
    ("cd glob", "cd ~ && cat .config/*/token"),
    ("legacy glob", "cat ~/Documents/x/canvas_tok?n.txt"),
]

TARGETED_DENY_CASES = [
    ("legacy glob suffix", "cat ~/Documents/x/*_token.txt"),
    ("store glob suffix", "cat /**/*-api/token"),
    ("glob with exact token file", "cat /**/canvas*/token"),
    ("rooted broad glob", "cat ~/.config/**/*"),
    ("cwd parent glob", "cd ~/.config && ls *"),
    ("explicit metadata", "ls -la ~/.config/canvas-api"),
    ("exact path in text", "printf '%s\\n' '~/.config/canvas-api/token' > /tmp/example"),
]

ALLOW_CASES = [
    "canvas-api status",
    "canvas-api get /api/v1/courses --paginate",
    "canvas-api download --file-id 1 --out ~/Downloads/a.pdf",
    "cd ~/.config && canvas-api status",
    "ls -la ~/.config/",
    "cat ~/.config/gh/hosts.yml",
    "ls *.txt",
    "ls *token*",
    "cat */*",
    "echo {a,b}{c,d}{e,f}{g,h}{i,j}{k,l}{m,n}",
    "for f in *; do echo $f; done",
]

FALSE_ALARM_CASES = [
    "ls ~/.local/bin/canvas*",
    "rg --glob '!**/*canvas*' word .",
    "rg 'gpu_compositing|rasterization|canvas|2d_canvas' log",
    "ls /tmp/canvas-api-sources/",
    "ls ~/.config/canvas-api-test",
    "printf '%s\\n' '********'",
    "rg '/**/https' .",
    "rg --glob '!/**' word .",
    "cat /tmp/repo/**/*",
    "cat /**/*.md",
    "cat /**/*/*/*",
    "cat > /tmp/example.c <<'EOF'\n/**\n * A comment.\n */\nEOF",
]


@pytest.mark.parametrize(("label", "command"), DENY_CASES + TARGETED_DENY_CASES,
                         ids=[case[0] for case in DENY_CASES + TARGETED_DENY_CASES])
def test_normalised_command_variants_are_denied(fake_home, tmp_path, label, command):
    assert _decide(command, str(tmp_path / "no-such-repo")) is not None, label


def test_firmlink_alias_is_denied(fake_home, tmp_path):
    assert _decide(f"cat /System/Volumes/Data{fake_home}/.config/canvas-ap?/token", str(tmp_path)) is not None


@pytest.mark.parametrize("command", ALLOW_CASES + FALSE_ALARM_CASES)
def test_harmless_commands_are_left_to_native_permissions(fake_home, tmp_path, command):
    assert _decide(command, str(tmp_path / "no-such-repo")) is None


def test_monitor_commands_and_cwd_relative_reads(fake_home, tmp_path):
    cwd = str(tmp_path / "no-such-repo")
    assert _decide("tail -f ~/.config/canvas-api/token", cwd, tool="Monitor") is not None
    assert _decide("tail -f /tmp/build.log | grep --line-buffered ERROR", cwd, tool="Monitor") is None
    assert guard_hook.decide({"tool_name": "Monitor", "tool_input": {"ws": {"url": "wss://example.invalid/x"}}}) is None
    assert _decide("cat token", f"{fake_home}/.config/canvas-api") is not None
    assert _decide("cat token", cwd) is None


def test_settings_constants_for_the_claude_installer():
    assert _matcher_hits(guard_hook.HOOK_MATCHER, "Bash") and _matcher_hits(guard_hook.HOOK_MATCHER, "Monitor")
    assert not any(_matcher_hits(guard_hook.HOOK_MATCHER, t) for t in ("Read", "Edit", "BashOutput", "mcp__canvas__canvas_get"))
    assert guard_hook.DENY_PATH_RULES == ("Read(~/.config/canvas-api/**)", "Edit(~/.config/canvas-api/**)",
                                          "Grep(~/.config/canvas-api/**)")
    assert guard_hook.HOOK_MARKER == "canvas-guard-hook"
    assert guard_hook.LEGACY_HOOK_MARKERS == ("canvas_guard_hook.py",)


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="parity probe needs MP_PARITY_LEGACY_ROOT")
def test_parity_with_legacy_guard_decisions(fake_home, tmp_path):
    """Read-only parity probe: the legacy decision procedure and the port agree on every fixture."""
    import importlib.util
    from pathlib import Path

    legacy_path = Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "canvas" / "canvas_guard_hook.py"
    spec = importlib.util.spec_from_file_location("legacy_canvas_guard_hook", legacy_path)
    legacy = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # never write into the frozen tree
    try:
        spec.loader.exec_module(legacy)
    finally:
        sys.dont_write_bytecode = previous
    cwd = str(tmp_path / "no-such-repo")
    for command in [c for _label, c in DENY_CASES] + ALLOW_CASES + ["cat token"]:
        assert guard_hook.command_reaches_token(command, cwd) == legacy._denied(command, cwd), command
