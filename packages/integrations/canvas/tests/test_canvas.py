"""Canvas token store and REST client against loopback fake Canvas + storage servers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest

from mpcanvas import client as canvas_client
from mpcanvas import store
from mpcanvas.client import CanvasClient, CanvasError, clear_token, save_token, token_fingerprint


def _code(fn, *args, **kwargs) -> str | None:
    try:
        fn(*args, **kwargs)
    except CanvasError as exc:
        return exc.code
    return None


def test_store_refuses_icloud_and_git_locations(isolated_home, fake_canvas, kit, tmp_path):
    documents = isolated_home / "Documents" / "canvas-store"
    assert _code(save_token, kit.token, base_url=fake_canvas.base_url, config_dir=documents, verify=False) == "unsafe_path"
    assert not documents.exists()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    assert _code(save_token, kit.token, base_url=fake_canvas.base_url, config_dir=repo / "cfg", verify=False) == "unsafe_path"
    assert _code(save_token, kit.token, base_url=fake_canvas.base_url, config_dir=Path("relative"), verify=False) == "bad_path"


def test_save_token_verifies_and_stores_private_files(isolated_home, fake_canvas, kit, tmp_path):
    cfg = tmp_path / "cfg"
    res = save_token(kit.token, base_url=fake_canvas.base_url, config_dir=cfg, verify=True)
    assert res["ok"] and res["user_id"] == 4242 and res["token_fingerprint"] == token_fingerprint(kit.token)
    assert kit.token not in json.dumps(res)
    assert (os.lstat(cfg).st_mode & 0o777) == 0o700
    assert (os.lstat(cfg / "token").st_mode & 0o777) == 0o600
    assert (os.lstat(cfg / "config.json").st_mode & 0o777) == 0o600
    config = json.loads((cfg / "config.json").read_text())
    assert kit.token not in json.dumps(config)
    assert config["base_url"] == fake_canvas.base_url and config["allowed_hosts"] == ["127.0.0.1"]
    status = CanvasClient(config_dir=cfg).status()
    assert status["configured"] and status["cached_user_id"] == 4242 and status["cached_user_name"] == "Test Student"


def test_save_token_rejects_bad_format_and_failed_verification(isolated_home, fake_canvas, tmp_path):
    cfg = tmp_path / "cfg"
    assert _code(save_token, "short", base_url=fake_canvas.base_url, config_dir=cfg) == "bad_token"
    assert _code(save_token, "x" * 20 + " y", base_url=fake_canvas.base_url, config_dir=cfg) == "bad_token"
    assert _code(save_token, "wrong-token-but-long-enough", base_url=fake_canvas.base_url, config_dir=cfg) == "http_401"
    assert not (cfg / "token").exists()
    assert _code(save_token, "x" * 20, config_dir=cfg, verify=False) == "bad_config"


def test_rotation_inherits_base_url_and_pinned_hosts(isolated_home, fake_canvas, kit, tmp_path):
    cfg = tmp_path / "cfg"
    save_token(kit.token, base_url=fake_canvas.base_url, allowed_hosts=["Files.Example.EDU"], config_dir=cfg, verify=False)
    save_token(kit.token, config_dir=cfg, verify=True)
    config = json.loads((cfg / "config.json").read_text())
    assert config["base_url"] == fake_canvas.base_url
    assert config["allowed_hosts"] == ["127.0.0.1", "files.example.edu"]
    assert _code(save_token, kit.token, allowed_hosts=["https://x"], config_dir=cfg, verify=False) == "bad_config"


def test_token_loader_is_private():
    for module in (canvas_client, store):
        public = sorted(n for n in dir(module)
                        if not n.startswith("_") and "token" in n.lower() and callable(getattr(module, n)))
        assert not hasattr(module, "load_token")
        assert set(public) <= {"clear_token", "save_token", "token_fingerprint"}, public
    assert {"clear_token", "save_token", "token_fingerprint"} <= set(canvas_client.__all__)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_loose_token_permissions_fail_closed(enrolled, mode):
    os.chmod(enrolled / "token", mode)
    assert _code(CanvasClient(config_dir=enrolled).status) == "bad_perms"
    os.chmod(enrolled / "token", 0o600)
    assert CanvasClient(config_dir=enrolled).status()["configured"] is True


def test_symlinked_token_and_loose_directory_fail_closed(enrolled, tmp_path):
    other = tmp_path / "sym-cfg"
    other.mkdir(mode=0o700)
    (other / "token").symlink_to(enrolled / "token")
    client = CanvasClient(config_dir=other, _base_url_override="http://127.0.0.1:1")
    assert _code(client.request, "GET", "/api/v1/x") == "bad_perms"
    os.chmod(enrolled, 0o755)
    assert _code(CanvasClient(config_dir=enrolled).status) == "bad_perms"


def test_canvas_token_environment_is_never_read(isolated_home, fake_canvas, kit, tmp_path, monkeypatch):
    monkeypatch.setenv("CANVAS_TOKEN", kit.token)
    monkeypatch.setenv("CANVAS_API_TOKEN", kit.token)
    client = CanvasClient(config_dir=tmp_path / "empty", _base_url_override=fake_canvas.base_url)
    assert _code(client.request, "GET", "/api/v1/users/self") == "not_configured"
    assert fake_canvas.requests == []


def test_status_without_token_reports_hint(isolated_home, tmp_path):
    status = CanvasClient(config_dir=tmp_path / "nothing").status()
    assert status["configured"] is False and status["base_url"] is None
    assert "canvas-api set-token" in status["hint"]


@pytest.mark.parametrize(("path", "code"), [
    ("/api/v1/users/self/tokens", "blocked_path"),
    ("/api/v1/users/1/tokens/5", "blocked_path"),
    ("/oauth2/token", "bad_path"),
    ("/login/canvas", "bad_path"),
    ("/api/v1/../users/self", "bad_path"),
    ("https://evil.example/api/v1/courses", "bad_path"),
    ("/api/v1/users\x00/self", "bad_path"),
])
def test_unsafe_paths_never_reach_the_network(enrolled, fake_canvas, path, code):
    assert _code(CanvasClient(config_dir=enrolled).request, "GET", path) == code
    assert fake_canvas.requests == []


def test_errors_scrub_token_and_401_explains_rotation(enrolled, fake_canvas, kit, tmp_path):
    client = CanvasClient(config_dir=enrolled)
    with pytest.raises(CanvasError) as exc:
        client.request("GET", "/api/v1/echo-secret")
    assert exc.value.code == "http_500" and exc.value.status == 500
    assert kit.token not in str(exc.value) and store.REDACTED in str(exc.value)
    stale = tmp_path / "stale"
    save_token("stale-token-0123456789", base_url=fake_canvas.base_url, config_dir=stale, verify=False)
    with pytest.raises(CanvasError) as exc:
        CanvasClient(config_dir=stale).request("GET", "/api/v1/users/self")
    assert exc.value.code == "http_401" and "canvas-api set-token" in str(exc.value)
    assert kit.token not in str(exc.value)


def test_pagination_merges_pages_and_reports_truncation(enrolled, fake_canvas):
    client = CanvasClient(config_dir=enrolled)
    res = client.request("GET", "/api/v1/courses", params={"include[]": ["term"]}, paginate=True)
    assert res["pages"] == 2 and res["count"] == 2 and res["truncated"] is False
    assert res["data"][0]["inc"] == ["term"] and res["data"][0]["per_page"] == ["100"]
    single = client.request("GET", "/api/v1/courses")
    assert single["has_next"] is True and single["status"] == 200
    capped = client.request("GET", "/api/v1/many", paginate=True, max_pages=3)
    assert capped["pages"] == 3 and capped["truncated"] is True and [d["page"] for d in capped["data"]] == [1, 2, 3]


def test_hostile_next_link_to_unpinned_port_is_ignored(enrolled, fake_canvas):
    res = CanvasClient(config_dir=enrolled).request("GET", "/api/v1/hostile-link", paginate=True)
    assert res["pages"] == 1 and res["truncated"] is False
    assert fake_canvas.s3_auth == []


def test_download_strips_bearer_on_cross_host_redirect_and_never_overwrites(enrolled, fake_canvas, kit, tmp_path):
    client = CanvasClient(config_dir=enrolled)
    dest = tmp_path / "out" / "lab1.pdf"
    res = client.download_file(dest, file_id=301)
    assert res["ok"] and res["sha256"] == hashlib.sha256(kit.pdf).hexdigest() and res["bytes"] == len(kit.pdf)
    assert res["filename"] == "lab1.pdf" and res["content_type"] == "application/pdf"
    assert dest.read_bytes() == kit.pdf and (os.lstat(dest).st_mode & 0o777) == 0o600
    assert fake_canvas.s3_auth == [None]
    dest.write_bytes(b"keep")
    assert _code(client.download_file, dest, file_id=301) == "exists"
    assert dest.read_bytes() == b"keep"
    client.download_file(dest, file_id=301, overwrite=True)
    assert dest.read_bytes() == kit.pdf
    assert not [p for p in dest.parent.iterdir() if p.name.startswith(".canvas-dl-")]
    assert _code(client.download_file, dest, file_id=301, url="https://x") == "bad_request"


def test_download_within_root_rejects_escape_and_symlinks(enrolled, fake_canvas, tmp_path):
    client = CanvasClient(config_dir=enrolled)
    root = tmp_path / "downloads"
    for bad in ("../escape.pdf", "/tmp/escape.pdf", "a/../../x.pdf", ""):
        assert _code(client.download_file, bad, file_id=301, within=root) == "bad_dest"
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    assert _code(client.download_file, "link/x.pdf", file_id=301, within=root) == "bad_dest"
    res = client.download_file("sub/lab1.pdf", file_id=301, within=root)
    assert Path(res["path"]) == (root / "sub" / "lab1.pdf").resolve()
    assert list(outside.iterdir()) == []


def test_download_url_scheme_and_private_targets_are_refused(enrolled, fake_canvas, monkeypatch):
    client = CanvasClient(config_dir=enrolled)
    assert _code(client.download_file, "/tmp/never-canvas", url="http://10.1.2.3/file") == "bad_url"
    assert _code(client.download_file, "/tmp/never-canvas", url="https://127.0.0.2/file") == "host_blocked"
    monkeypatch.delenv("CANVAS_API_ALLOW_INSECURE_LOCALHOST")
    assert _code(client.status) == "bad_config"
    assert not Path("/tmp/never-canvas").exists()


def test_write_methods_delete_and_graphql(enrolled, fake_canvas):
    client = CanvasClient(config_dir=enrolled)
    graded = client.request("PUT", "/api/v1/courses/1001/assignments/10/submissions/99",
                            form_body={"submission[posted_grade]": "95"})
    assert graded["data"] == {"graded": True, "grade": "95"}
    deleted = client.request("DELETE", "/api/v1/courses/1001/assignments/10/submissions/99/comments/5")
    assert deleted["data"]["deleted"] == 5
    created = client.request("POST", "/api/v1/courses/1001/discussion_topics", json_body={"title": "Ünïcode"})
    assert created["data"]["created"] == {"title": "Ünïcode"}
    gql = client.graphql("mutation { postAssignmentGrades }", variables={"id": "10"})
    assert gql["data"]["echo_vars"] == {"id": "10"}
    assert _code(client.request, "TRACE", "/api/v1/x") == "bad_method"
    assert _code(client.request, "POST", "/api/v1/x", json_body={}, form_body={}) == "bad_request"
    assert _code(client.graphql, "  ") == "bad_request"


def test_sessionless_launch_returns_url_for_local_scripts(enrolled, fake_canvas):
    res = CanvasClient(config_dir=enrolled).sessionless_launch(1001, tool_id=77, assignment_id=7)
    assert res["ok"] and res["id"] == 77 and "SECRET_LTI" in res["url"]
    path = [p for _method, p in fake_canvas.requests if "sessionless_launch" in p][0]
    assert "id=77" in path and "launch_type=course_navigation" in path and "assignment_id=7" in path
    assert _code(CanvasClient(config_dir=enrolled).sessionless_launch, "84x") == "bad_request"


def test_upload_three_step_flow_strips_bearer_and_confirms_with_get(enrolled, fake_canvas, tmp_path):
    src = tmp_path / "fixed.pdf"
    src.write_bytes(b"%PDF-1.7\nUPLOAD17")
    client = CanvasClient(config_dir=enrolled)
    before = len(fake_canvas.requests)
    assert _code(client.upload_file, "/api/v1/folders/55/files", src, expected_sha256="0" * 64) == "sha256_mismatch"
    assert len(fake_canvas.requests) == before
    res = client.upload_file("/api/v1/folders/55/files", src, on_duplicate="overwrite",
                             expected_sha256=hashlib.sha256(src.read_bytes()).hexdigest())
    assert res == {"ok": True, "status": 200, "file_id": 777, "display_name": "fixed.pdf", "filename": "fixed.pdf",
                   "size": 17, "content_type": "application/pdf"}
    assert "SHOULD_NOT_LEAK" not in json.dumps(res)
    assert fake_canvas.s3_auth == [None] and fake_canvas.confirm_methods == ["GET"]
    assert b"UPLOAD17" in fake_canvas.s3_upload_body and b'name="key"' in fake_canvas.s3_upload_body
    step1 = fake_canvas.bodies["POST /api/v1/folders/55/files"]
    assert "name=fixed.pdf" in step1 and "size=17" in step1 and "on_duplicate=overwrite" in step1
    assert _code(client.upload_file, "/api/v1/folders/55", src) == "bad_path"
    assert _code(client.upload_file, "/api/v1/folders/55/files", tmp_path / "missing.pdf") == "file_not_found"


def test_upload_confirmation_to_unpinned_host_is_refused(enrolled, fake_canvas, tmp_path):
    src = tmp_path / "f.pdf"
    src.write_bytes(b"data")
    with pytest.raises(CanvasError) as exc:
        CanvasClient(config_dir=enrolled).upload_file("/api/v1/folders/56/files", src)
    assert exc.value.code == "host_blocked" and "upload step 3" in str(exc.value)
    assert fake_canvas.s3_auth == [None]


def test_clear_token_removes_token_and_cached_identity(enrolled, fake_canvas, kit):
    save_token(kit.token, config_dir=enrolled, verify=True)
    res = clear_token(enrolled)
    assert res["removed"] is True and not (enrolled / "token").exists()
    config = json.loads((enrolled / "config.json").read_text())
    assert "user_id" not in config and "token_fingerprint" not in config and config["base_url"] == fake_canvas.base_url
    assert clear_token(enrolled)["removed"] is False


def test_injected_transport_still_pins_bearer_to_canvas_hosts(isolated_home, tmp_path):
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "canvas.example.edu":
            return httpx.Response(302, headers={"Location": "https://storage.example.com/obj?sig=1"})
        return httpx.Response(200, json={"ok": 1})

    def make(address: str) -> CanvasClient:
        return CanvasClient(config_dir=tmp_path / "unused", transport=httpx.MockTransport(handler),
                            resolver=lambda _host: [address], _token_override="7~injected-token-value",
                            _base_url_override="https://canvas.example.edu")

    assert make("93.184.216.34").request("GET", "/api/v1/courses")["data"] == {"ok": 1}
    assert seen == [("canvas.example.edu", "Bearer 7~injected-token-value"), ("storage.example.com", None)]
    assert _code(make("10.0.0.5").request, "GET", "/api/v1/courses") == "host_blocked"
    assert _code(make("93.184.216.34").request, "GET", "/api/v1/x?access=7~injected-token-value") == "host_blocked"


def test_stripped_bearer_is_never_restored_when_a_redirect_returns_to_canvas(isolated_home, tmp_path):
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/api/v1/start":
            return httpx.Response(302, headers={"Location": "https://storage.example.com/bounce"})
        if request.url.path == "/bounce":
            return httpx.Response(302, headers={"Location": "https://canvas.example.edu/api/v1/final"})
        return httpx.Response(200, json={"done": True})

    client = CanvasClient(config_dir=tmp_path / "unused", transport=httpx.MockTransport(handler),
                          resolver=lambda _host: ["93.184.216.34"], _token_override="7~injected-token-value",
                          _base_url_override="https://canvas.example.edu")
    assert client.request("GET", "/api/v1/start")["data"] == {"done": True}
    assert [auth for _host, _path, auth in seen] == ["Bearer 7~injected-token-value", None, None]
