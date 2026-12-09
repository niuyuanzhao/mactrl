"""``python -m mpcanvas.cli`` (the ``canvas-api`` entry point) as a subprocess against loopback fakes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from mpcanvas.client import CanvasClient, token_fingerprint


def _cli(kit, *args: str, stdin: str | None = None, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([kit.python, "-B", "-m", "mpcanvas.cli", *args], input=stdin, env=kit.env(extra),
                          capture_output=True, text=True, timeout=30, start_new_session=True)


def _assert_no_leak(kit, proc: subprocess.CompletedProcess) -> None:
    assert kit.token not in proc.stdout and kit.token not in proc.stderr


def test_status_exit_codes_hint_and_verify(isolated_home, fake_canvas, kit, tmp_path):
    missing = _cli(kit, "status")
    assert missing.returncode == 1
    body = json.loads(missing.stdout)
    assert body["configured"] is False and "canvas-api set-token" in body["hint"]
    get_missing = _cli(kit, "get", "/api/v1/courses")
    assert get_missing.returncode == 1 and json.loads(get_missing.stderr)["code"] == "not_configured"

    from mpcanvas.client import save_token
    save_token(kit.token, base_url=fake_canvas.base_url, config_dir=tmp_path / "cfg", verify=False)
    ok = _cli(kit, "status", "--verify")
    assert ok.returncode == 0, ok.stderr
    body = json.loads(ok.stdout)
    assert body["verified"] is True and body["user_id"] == 4242
    assert body["token_fingerprint"] == token_fingerprint(kit.token)
    _assert_no_leak(kit, ok)


def test_get_pagination_out_file_and_raw_data(enrolled, fake_canvas, kit, tmp_path):
    paged = _cli(kit, "get", "/api/v1/courses", "--param", "include[]=term", "--param", "include[]=teachers", "--paginate")
    assert paged.returncode == 0, paged.stderr
    body = json.loads(paged.stdout)
    assert body["pages"] == 2 and body["count"] == 2 and body["data"][0]["inc"] == ["term", "teachers"]
    raw = _cli(kit, "get", "/api/v1/users/self", "--raw-data")
    assert json.loads(raw.stdout) == {"id": 4242, "name": "Test Student"}
    out = tmp_path / "nested" / "courses.json"
    saved = _cli(kit, "get", "/api/v1/courses", "--paginate", "--max-pages", "1", "--out", str(out))
    summary = json.loads(saved.stdout)
    assert summary["saved_to"] == str(out.resolve()) and summary["count"] == 1 and summary["truncated"] is True
    assert "data" not in summary and json.loads(out.read_text())[0]["id"] == 1001
    bad = _cli(kit, "get", "/api/v1/courses", "--param", "novalue")
    assert bad.returncode == 1 and json.loads(bad.stderr)["code"] == "bad_arg"
    usage = _cli(kit, "get")
    assert usage.returncode == 2


def test_write_form_json_stdin_and_delete(enrolled, fake_canvas, kit, tmp_path):
    graded = _cli(kit, "write", "put", "/api/v1/courses/1001/assignments/10/submissions/99",
                  "--form", "submission[posted_grade]=95", "--raw-data")
    assert graded.returncode == 0 and json.loads(graded.stdout) == {"graded": True, "grade": "95"}
    created = _cli(kit, "write", "POST", "/api/v1/courses/1001/discussion_topics", "--json-file", "-",
                   stdin='{"title": "t"}')
    assert json.loads(created.stdout)["data"]["created"] == {"title": "t"}
    body_file = tmp_path / "body.json"
    body_file.write_text('{"title": "file"}')
    from_file = _cli(kit, "write", "POST", "/api/v1/courses/1001/discussion_topics", "--json-file", str(body_file))
    assert json.loads(from_file.stdout)["data"]["created"] == {"title": "file"}
    deleted = _cli(kit, "write", "DELETE", "/api/v1/courses/1001/assignments/10/submissions/99/comments/5")
    assert json.loads(deleted.stdout)["data"]["deleted"] == 5
    both = _cli(kit, "write", "POST", "/api/v1/x", "--json", "{}", "--json-file", str(body_file))
    assert both.returncode == 1 and json.loads(both.stderr)["code"] == "bad_arg"
    blocked = _cli(kit, "write", "DELETE", "/api/v1/users/self/tokens/1")
    assert blocked.returncode == 1 and json.loads(blocked.stderr)["code"] == "blocked_path"


def test_download_refuses_overwrite_unless_asked(enrolled, fake_canvas, kit, tmp_path):
    dest = tmp_path / "dl" / "lab1.pdf"
    first = _cli(kit, "download", "--file-id", "301", "--out", str(dest))
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["sha256"] == hashlib.sha256(kit.pdf).hexdigest()
    dest.write_bytes(b"mine")
    again = _cli(kit, "download", "--file-id", "301", "--out", str(dest))
    assert again.returncode == 1 and json.loads(again.stderr)["code"] == "exists" and dest.read_bytes() == b"mine"
    forced = _cli(kit, "download", "--file-id", "301", "--out", str(dest), "--overwrite")
    assert forced.returncode == 0 and dest.read_bytes() == kit.pdf
    assert fake_canvas.s3_auth == [None, None]


def test_upload_and_graphql(enrolled, fake_canvas, kit, tmp_path):
    src = tmp_path / "fixed.pdf"
    src.write_bytes(b"%PDF-1.7\nUPLOAD17")
    up = _cli(kit, "upload", "/api/v1/folders/55/files", str(src), "--on-duplicate", "rename", "--extra", "x_field=1")
    assert up.returncode == 0, up.stderr
    assert json.loads(up.stdout)["file_id"] == 777 and "SHOULD_NOT_LEAK" not in up.stdout
    step1 = fake_canvas.bodies["POST /api/v1/folders/55/files"]
    assert "on_duplicate=rename" in step1 and "x_field=1" in step1
    assert fake_canvas.confirm_methods == ["GET"] and fake_canvas.s3_auth == [None]
    query_file = tmp_path / "q.graphql"
    query_file.write_text("query { me }")
    gql = _cli(kit, "graphql", "--query-file", str(query_file), "--vars", '{"a": 1}')
    body = json.loads(gql.stdout)
    assert body["data"]["echo_query"] == "query { me }" and body["data"]["echo_vars"] == {"a": 1}
    empty = _cli(kit, "graphql")
    assert empty.returncode == 1 and json.loads(empty.stderr)["code"] == "bad_arg"


def test_sessionless_launch_never_prints_the_one_time_url(enrolled, fake_canvas, kit):
    proc = _cli(kit, "sessionless-launch", "1001", "--tool-id", "77")
    assert proc.returncode == 0, proc.stderr
    body = json.loads(proc.stdout)
    assert body["id"] == 77 and body["name"] == "Example Tool" and "url" not in body
    assert "SECRET_LTI" not in proc.stdout + proc.stderr


def test_unauthorized_message_names_set_token_and_scrubs(enrolled, fake_canvas, kit, tmp_path):
    leak = _cli(kit, "get", "/api/v1/echo-secret")
    assert leak.returncode == 1 and "[REDACTED_CANVAS_TOKEN]" in leak.stderr
    _assert_no_leak(kit, leak)
    from mpcanvas.client import save_token
    save_token("revoked-token-0123456789", config_dir=enrolled, verify=False)
    proc = _cli(kit, "status", "--verify")
    err = json.loads(proc.stderr)
    assert proc.returncode == 1 and err["code"] == "http_401" and err["status"] == 401
    assert "canvas-api set-token" in err["error"]


def test_clear_token(enrolled, kit):
    proc = _cli(kit, "clear-token")
    assert proc.returncode == 0 and json.loads(proc.stdout)["removed"] is True
    assert not (enrolled / "token").exists()


def test_set_token_refuses_pipes(isolated_home, fake_canvas, kit, tmp_path):
    proc = _cli(kit, "set-token", "--base-url", fake_canvas.base_url, stdin=kit.token + "\n")
    assert proc.returncode != 0 and json.loads(proc.stderr)["code"] == "no_tty"
    _assert_no_leak(kit, proc)
    assert not (tmp_path / "cfg" / "token").exists()


# The PTY is driven from a separate single-threaded interpreter: forking a pseudo-terminal from
# this multi-threaded test process (fake servers run on threads) is unsafe and warns under -W error.
_PTY_DRIVER = r"""
import json, os, pty, select, sys, time
answer = sys.stdin.readline().rstrip("\n")
pid, fd = pty.fork()
if pid == 0:
    os.execv(sys.executable, [sys.executable, "-B", "-m", "mpcanvas.cli", *sys.argv[1:]])
buf, sent, status = b"", False, None
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    ready, _, _ = select.select([fd], [], [], 0.2)
    if ready:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        if not sent and b"Token" in buf:
            os.write(fd, (answer + "\n").encode())
            sent = True
        continue
    done, status = os.waitpid(pid, os.WNOHANG)
    if done == pid:
        break
    status = None
os.close(fd)
if status is None:
    done, status = os.waitpid(pid, os.WNOHANG)
    if done != pid:
        os.kill(pid, 9)
        _, status = os.waitpid(pid, 0)
print(json.dumps({"rc": os.waitstatus_to_exitcode(status), "out": buf.decode("utf-8", "replace")}))
"""


def _run_in_pty(kit, args: list[str], answer: str) -> tuple[int, str]:
    proc = subprocess.run([kit.python, "-B", "-c", _PTY_DRIVER, *args], input=answer + "\n", env=kit.env(),
                          capture_output=True, text=True, timeout=40, start_new_session=True)
    result = json.loads(proc.stdout)
    return result["rc"], result["out"]


@pytest.mark.parametrize("use_site", [False, True])
def test_set_token_in_real_pty_without_echo(isolated_home, fake_canvas, kit, tmp_path, use_site):
    if use_site:
        site = tmp_path / "site.json"
        site.write_text(json.dumps({"base_url": fake_canvas.base_url, "allowed_hosts": ["files.example.edu"]}))
        args = ["set-token", "--site", str(site)]
    else:
        args = ["set-token", "--base-url", fake_canvas.base_url, "--allowed-host", "files.example.edu"]
    rc, transcript = _run_in_pty(kit, args, kit.token)
    assert rc == 0, transcript
    assert kit.token not in transcript and token_fingerprint(kit.token) in transcript
    cfg = Path(os.environ["CANVAS_API_CONFIG_DIR"])
    assert CanvasClient(config_dir=cfg).status()["token_fingerprint"] == token_fingerprint(kit.token)
    assert json.loads((cfg / "config.json").read_text())["allowed_hosts"] == ["127.0.0.1", "files.example.edu"]


def test_set_token_rejects_malformed_site_file(isolated_home, kit, tmp_path):
    site = tmp_path / "site.json"
    site.write_text(json.dumps({"base_url": "https://x.example", "token": "nope"}))
    proc = _cli(kit, "set-token", "--site", str(site))
    assert proc.returncode == 1 and json.loads(proc.stderr)["code"] == "bad_config"


def test_private_site_declaration_matches_the_set_token_schema():
    from mpcanvas.cli import SiteDeclaration

    site = Path(__file__).resolve().parents[5] / "config-private" / "claude" / "canvas" / "site.json"
    if not site.is_file():
        pytest.skip("config-private site declaration not checked out")
    declared = SiteDeclaration.model_validate_json(site.read_text(encoding="utf-8"))
    assert declared.base_url.startswith("https://") and declared.allowed_hosts
