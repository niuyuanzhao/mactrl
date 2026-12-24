"""The hook lends the reviewer the files that decide what a command does, nothing private, and never breaks a call."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from mpclaude import claude_profile, review_files

ALLOW = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}


@pytest.fixture
def gateway() -> Iterator[tuple[str, list[dict], list[object]]]:
    """An endpoint that answers with ``answers`` in turn and keeps what it was sent."""
    seen: list[dict] = []
    answers: list[object] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append({"home": self.headers.get("X-Mactrl-Home"), "body": json.loads(body)})
            data = json.dumps(answers.pop(0)).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen, answers
    server.shutdown()
    server.server_close()


def _hook(url: str, event: dict, home: Path, tmp_path: Path) -> dict:
    program = tmp_path / "bin" / claude_profile.REVIEW_FILES_COMMAND
    program.parent.mkdir(exist_ok=True)
    source = Path(review_files.__file__).resolve()
    program.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{source}' \"$@\"\n")
    program.chmod(0o755)
    ctx = claude_profile.SetupContext(bin_dir=program.parent, gateway_url=url)
    hook = claude_profile.auto_mode_bridge_declaration(ctx).hooks["PreToolUse"]["hooks"][0]
    done = subprocess.run(["/bin/sh", "-c", hook["command"]], input=json.dumps(event), capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(home)}, timeout=60, check=True)
    return json.loads(done.stdout)


def test_hook_sends_only_the_script_that_was_asked_for(gateway, tmp_path: Path) -> None:
    url, seen, answers = gateway
    home = tmp_path / "home"
    (home / "repo").mkdir(parents=True)
    (home / "repo" / "run.sh").write_text("echo 'it''s \\ fine' $HOME\n")
    (home / "repo" / "secret.sh").write_text("not named")
    event = {"tool_name": "Bash", "cwd": str(home), "tool_input": {"command": "cd repo && bash run.sh 'a\\b' \"$X\" %s"}}
    (home / "repo" / "notes.md").write_text("not named, not source")
    answers += [{"needFiles": [f"{home}/repo/run.sh", f"{home}/run.sh", f"{home}/repo/secret.sh", f"{home}/repo/notes.md"]}, ALLOW]
    assert _hook(url, event, home, tmp_path) == ALLOW
    assert [call["home"] for call in seen] == [str(home)] * 2 and seen[0]["body"] == event
    assert seen[1]["body"] == {**event, "mactrlFiles": [{
        f"{home}/repo/run.sh": "echo 'it''s \\ fine' $HOME\n", f"{home}/run.sh": None, f"{home}/repo/secret.sh": False,
        f"{home}/repo/notes.md": False}]}


def test_scripts_named_by_scripts_follow_in_later_rounds(gateway, tmp_path: Path) -> None:
    url, seen, answers = gateway
    for name, text in (("a.sh", "./b.sh"), ("b.sh", "./c.sh"), ("c.sh", "echo")):
        (tmp_path / name).write_text(text)
    event = {"tool_name": "Bash", "tool_input": {"command": "bash $HOME/a.sh"}}
    a, b, c = (f"{tmp_path}/{name}.sh" for name in "abc")
    answers += [{"needFiles": [b, "$HOME/a.sh"]}, {"needFiles": [c, "$NOWHERE/a.sh"]}, ALLOW]
    assert _hook(url, event, tmp_path, tmp_path) == ALLOW
    assert seen[-1]["body"]["mactrlFiles"] == [{b: "./c.sh", "$HOME/a.sh": None, a: "./b.sh"}, {c: "echo", "$NOWHERE/a.sh": None}]
    answers += [{"needFiles": [a]}] * (review_files.MAX_ROUNDS + 1)
    assert _hook(url, event, tmp_path, tmp_path) == json.loads(review_files.NO_OPINION), "no endless asking"


def test_an_ordinary_answer_costs_one_request_and_trouble_leaves_the_choice_to_claude(gateway, tmp_path: Path) -> None:
    url, seen, answers = gateway
    event = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
    said = {"hookSpecificOutput": {"permissionDecisionReason": 'the word "needFiles" is only text', "x": "100%"}}
    answers += [ALLOW, said]
    assert [_hook(url, event, tmp_path, tmp_path) for _ in range(2)] == [ALLOW, said] and len(seen) == 2
    nothing = json.loads(review_files.NO_OPINION)
    assert _hook("http://127.0.0.1:9", event, tmp_path, tmp_path) == nothing
    answers += [{"needFiles": ["/tmp/x.sh"]}, "not an answer"]
    assert _hook(url, event, tmp_path, tmp_path) == nothing


def test_credentials_links_and_odd_files_are_never_sent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for name in (".ssh/key.sh", ".config/x.sh", ".env", ".claude/hooks/ok.sh", "ok.py", "Library/Keychains/k.sh", "bin.sh"):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\x00" if name == "bin.sh" else b"text")
    (home / "link.sh").symlink_to(home / "ok.py")
    (home / "alias").symlink_to(home / ".ssh")
    (home / "big.sh").write_text("x" * 200_000)
    (home / "folder.sh").mkdir()

    def sent(name: str, command: str | None = None) -> str | None:
        return review_files.read_file(f"{home}/{name}", command or f"bash {name}", home=str(home))

    assert sent("ok.py") == "text" and sent(".claude/hooks/ok.sh") == "text"
    assert len(sent("big.sh") or "") == review_files.MAX_BYTES
    for name in (".ssh/key.sh", ".config/x.sh", ".env", "Library/Keychains/k.sh", "bin.sh", "link.sh", "alias/key.sh",
                 "folder.sh", "missing.sh", "repo/../.ssh/key.sh"):
        assert sent(name) is None, name
    assert sent("ok.py", "ls") is None, "only files the command names"
    for name in ("passwords.txt", "api_token", "db-secrets.yaml", "get_token.sh", "grades.csv", "run"):
        (home / name).write_text("text")
    assert [name for name in ("passwords.txt", "api_token", "db-secrets.yaml", "get_token.sh", "grades.csv") if sent(name)] == [
        "get_token.sh", "grades.csv"], "the command names them all; data named after a credential stays here"
    script = "please read passwords.txt grades.csv db-secrets.yaml, then ./get_token.sh and ./run"
    assert [name for name in ("passwords.txt", "grades.csv", "db-secrets.yaml", "get_token.sh", "run")
            if review_files.read_file(f"{home}/{name}", "bash a.sh", home=str(home), sent=[script])] == [
        "get_token.sh", "run"], "the text of a script cannot ask for data"
    assert review_files.read_file("ok.py", "ok.py", home=str(home)) is None


def _tree(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"text of {name}")


def test_a_file_of_the_project_is_found_although_nothing_names_it(gateway, tmp_path: Path) -> None:
    url, seen, answers = gateway
    home = tmp_path / "home"
    repo, other = home / "work" / "app", home / "work" / "other"
    _tree(repo, ".git/config", "Makefile", "src/pkg/cli.py", "src/pkg/box.py", "tools/one.py", "a/two.py", "b/two.py",
          "c/two.py", "d/two.py", ".venv/hidden.py", "node_modules/dep.js", "conf/api_token.py", "secrets/load.py", "data.json")
    _tree(other, "far.py")
    event = {"tool_name": "Bash", "cwd": str(repo), "tool_input": {"command": "make deploy && python3 -m pkg.cli"}}

    def answer(*names: str) -> dict[str, object]:
        answers.extend([{"needFiles": [f"{repo}/{name}" for name in names]}, ALLOW])
        assert _hook(url, event, home, tmp_path) == ALLOW
        lent = seen[-1]["body"]["mactrlFiles"][0]
        return {path.removeprefix(f"{repo}/"): text for path, text in lent.items()}

    assert answer("Makefile", "pkg/cli.py", "box.py") == {
        "Makefile": "text of Makefile", "pkg/cli.py": None, "src/pkg/cli.py": "text of src/pkg/cli.py",
        "box.py": None, "src/pkg/box.py": "text of src/pkg/box.py"}
    assert answer("wrong/one.py", "two.py", "far.py", "hidden.py", "dep.js", "x.json") == dict.fromkeys(
        ("wrong/one.py", "two.py", "far.py", "hidden.py", "dep.js", "x.json")), "ambiguous, elsewhere, hidden, installed or data"
    assert answer("conf/api_token.py", "secrets/load.py", "data.json", "api_token.py", "../other/far.py") == {
        "conf/api_token.py": False, "secrets/load.py": False, "data.json": False, "api_token.py": None,
        "conf/api_token.py": False, "../other/far.py": False}
    (repo / "box.py").symlink_to("/etc/hosts")
    assert answer("box.py") == {"box.py": False}, "a namesake elsewhere does not stand in for a file that is there"


def test_what_counts_as_the_project(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _tree(home, "Documents/paper/fig/plot.py", "Documents/loose.py", "repo/.git/x", "repo/deep/er/a.py", "tool/pyproject.toml",
          "work/tool/pyproject.toml", "work/tool/src/m.py", ".ssh/x/run.py", ".claude/jobs/1/run.py", "Library/App/x/run.js")

    def project(cwd: str, command: str = "") -> set[str]:
        found = review_files.projects(command, str(home / cwd), [], home=str(home))
        return {str(Path(path).relative_to(home)) for path in found.values()}

    assert project("Documents/paper/fig") == {"Documents/paper/fig"}
    assert project("repo/deep/er") == {"repo"} and project("work/tool/src") == {"work/tool"}
    for wide in ("", "Documents", "tool", ".ssh/x", "Library/App/x"):
        assert project(wide) == set(), wide
    assert project("", "python3 .claude/jobs/1/run.py") == {".claude/jobs/1"}
    assert project("Documents", "cd paper/fig; python3 plot.py") == {"Documents/paper/fig"}
    assert project("", f"X={home}/repo/deep; python3 $X/a.py") == {"repo"}
    assert review_files.projects("ls /etc", "/", [], home=str(home)) == {}


def test_a_project_too_large_to_look_through_gives_no_guess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tree(tmp_path, *(f"p/{i}.py" for i in range(6)))
    assert len(review_files.sources([f"{tmp_path}/p"])) == 6
    monkeypatch.setattr(review_files, "_SEARCH_ENTRIES", 5)
    assert review_files.sources([f"{tmp_path}/p"]) == []
