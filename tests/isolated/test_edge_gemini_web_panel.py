"""Real Edge contract for the Gemini Web service tab, its status strip and the helper login flow."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from urllib.parse import urlsplit

from test_edge_control_panel_code import _open_panel, _proxy_routes, _send, _service_workspace, _Services, _tab

_HELPER = r"""#!/bin/sh
# Stand-in for the login helper CLI: phase lines, then a result once the test signs in.
ctl="$(dirname "$0")/login-ctl"
case " $* " in
  *" --cancel "*)
    if [ -e "$ctl/cancel-ok" ]; then
      echo '{"event":"result","ok":true,"message":"fixture cleanup done"}'
      exit 0
    fi
    echo '{"event":"result","ok":false,"error":"cleanup_failed","message":"fixture helper still running"}'
    exit 1;;
esac
echo '{"event":"phase","phase":"starting","message":"fixture starting"}'
echo '{"event":"phase","phase":"helper_ready","message":"fixture helper ready","url_hint":"gwlogin"}'
while [ ! -e "$ctl/signed-in" ]; do sleep 0.1; done
echo '{"event":"phase","phase":"importing","message":"fixture importing"}'
echo '{"event":"phase","phase":"verifying","message":"fixture verifying"}'
echo '{"event":"result","ok":true,"account":"fixture-gw","state":"ready"}'
"""


class _WebAdmin(_Services):
    """Both admin protocols on one stub; the session cookie name tells the services apart."""

    def __init__(self):
        super().__init__()
        self.gw_state = "auth_required"

    def __call__(self, request):
        path = urlsplit(request.path).path
        cookie = request.headers.get("Cookie") or ""
        if path == "/api/auth/login" and request.command == "POST":
            request.send_response(200)
            for name in ("gw_admin", "aistudio_admin"):
                request.send_header("Set-Cookie", f"{name}=fixture-session; Path=/; HttpOnly")
            request.send_header("Content-Type", "application/json")
            request.send_header("Content-Length", "11")
            request.end_headers()
            request.wfile.write(b'{"ok":true}')
        elif path == "/api/accounts" and "gw_admin=" in cookie:
            _send(request, {"accounts": [{"account_id": "fixture-gw", "email": "gw-fixture@example.invalid",
                                          "state": self.gw_state}]})
        elif path == "/api/accounts" and "aistudio_admin=" in cookie:
            _send(request, {"accounts": [{"id": "fixture-a2a", "label": "a2a fixture", "state": "ready"}]})
        elif path == "/" and "gw_admin=" in cookie:
            _send(request, b"<!doctype html><html><head></head><body><h1>Gemini Web fixture</h1></body></html>",
                  content_type="text/html")
        elif path == "/" and "aistudio_admin=" in cookie:
            _send(request, b"<!doctype html><html><head></head><body><h1>Login helper fixture</h1></body></html>",
                  content_type="text/html")
        else:
            super().__call__(request)


def _shot(page, tmp_path: Path, name: str) -> None:
    """Keep evidence in the test directory; copy it out only when MP_EDGE_SHOTS names a folder."""
    target = tmp_path / f"A-{name}.png"
    page.screenshot(path=str(target))
    if os.environ.get("MP_EDGE_SHOTS"):
        shutil.copy2(target, Path(os.environ["MP_EDGE_SHOTS"]) / target.name)


def test_gemini_web_tab_status_strip_helper_login_and_cleanup_retry(edge_workspace, monkeypatch, tmp_path):
    from playwright.sync_api import expect

    services = _WebAdmin()
    ws = _service_workspace(edge_workspace, monkeypatch, services)
    original = ws._upstream_args

    def settings(upstream):
        args = original(upstream)
        settings_file = ws.root / "bundle-settings.json"
        config = json.loads(settings_file.read_text())
        panel = config["control-panel"]
        secret = ws.state / "admin-password"
        secret.write_text("isolated-fixture\n")
        secret.chmod(0o600)
        ref = {"source": "plain_file", "location": str(secret), "require_mode_0600": True}
        panel["proxies"] = {"admin_sessions": {name: {"password": {"name": f"{name}-fixture", **ref}}
                                               for name in ("a2a", "gw", "gwlogin")}}
        helper = ws.root / "fake-mactrl-docker"
        helper.write_text(_HELPER)
        helper.chmod(0o700)
        (ws.root / "login-ctl").mkdir()
        panel["gateway"]["docker_bin"] = str(helper)
        settings_file.write_text(json.dumps(config))
        return args

    monkeypatch.setattr(ws, "_upstream_args", settings)
    with ws:
        ctl = ws.root / "login-ctl"
        page = ws.open_page(path=None)
        _proxy_routes(ws, page)
        page.goto(ws.url)
        _open_panel(page)
        port = urlsplit(ws.url).port
        tabs = page.locator(".cp-tabstrip > button")
        names = tabs.evaluate_all("nodes => nodes.map((n) => n.dataset.v)")
        assert names.index("gw") == names.index("a2a") + 1
        _tab(page, "gw").click()

        strip = page.locator(".cp-web-bridge")
        frame = page.locator(".cp-frame")
        start = strip.get_by_role("button", name="用 Camoufox 重新登录", exact=True)
        cancel = strip.get_by_role("button", name="取消登录", exact=True)
        job = strip.locator(".cp-bridge-job")
        hint = strip.locator(".cp-bridge-hint")
        expired = strip.locator(".cp-bridge-badge.warn", has_text="gw-fixture@example.invalid · 需重新登录")
        expect(expired).to_be_visible(timeout=10_000)
        assert expired.evaluate("n => getComputedStyle(n).backgroundColor") == "rgb(71, 41, 43)"
        expect(frame).to_have_attribute("src", f"http://127.0.0.1:{port + 8}/")
        expect(page.frame_locator(".cp-frame").locator("h1")).to_have_text("Gemini Web fixture")
        expect(hint).to_be_hidden()
        _shot(page, tmp_path, "gw-needs-login")

        start.click()
        expect(hint).to_be_visible(timeout=10_000)
        expect(hint).to_contain_text("「账号」→「添加账号」→「浏览器登录」")
        expect(job).to_contain_text("登录助手已就绪 · fixture helper ready")
        expect(frame).to_have_attribute("src", f"http://127.0.0.1:{port + 12}/")
        expect(page.frame_locator(".cp-frame").locator("h1")).to_have_text("Login helper fixture")
        expect(start).to_be_hidden()
        expect(cancel).to_be_visible()
        _shot(page, tmp_path, "gw-helper-login")

        services.gw_state = "ready"
        (ctl / "signed-in").touch()
        expect(job).to_contain_text("登录已完成", timeout=10_000)
        expect(frame).to_have_attribute("src", f"http://127.0.0.1:{port + 8}/")
        expect(page.frame_locator(".cp-frame").locator("h1")).to_have_text("Gemini Web fixture")
        expect(strip.locator(".cp-bridge-badge.ok", has_text="gw-fixture@example.invalid · 就绪")).to_be_visible()
        expect(hint).to_be_hidden()
        expect(cancel).to_be_hidden()
        _shot(page, tmp_path, "gw-login-done")

        (ctl / "signed-in").unlink()
        start.click()
        expect(hint).to_be_visible(timeout=10_000)
        ws.allow_http("POST", "/api/web-bridges/gw/login/cancel", 503)
        cancel.click()
        expect(job).to_contain_text("清理未完成", timeout=15_000)
        expect(job).to_contain_text("fixture helper still running")
        expect(cancel).to_be_visible()
        expect(start).to_be_hidden()
        expect(frame).to_have_attribute("src", f"http://127.0.0.1:{port + 8}/")
        _shot(page, tmp_path, "gw-cleanup-pending")

        _tab(page, "a2a").click()
        _tab(page, "gw").click()
        expect(job).to_contain_text("清理未完成", timeout=10_000)
        expect(cancel).to_be_visible()
        (ctl / "cancel-ok").touch()
        cancel.click()
        expect(cancel).to_be_hidden(timeout=15_000)
        expect(start).to_be_visible()
        expect(job).not_to_contain_text("清理未完成")
        _shot(page, tmp_path, "gw-cleanup-retried")
