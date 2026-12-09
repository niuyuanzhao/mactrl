"""Loopback fake Canvas + fake storage servers and an isolated token store for the Canvas suites.

Two servers on distinct ephemeral ports make cross-host redirects observable: the storage
server records every Authorization header it receives, so a leaked bearer token is visible.
Nothing here touches the real ``~/.config/canvas-api``, a real Canvas host, or ``~/.claude``.
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import sys
import threading
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

SECRET_TOKEN = "9999~TestSecretCanvasTokenAbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
PDF_BYTES = b"%PDF-1.7\nMOCK_CANVAS_FILE_BYTES_42\n"
SRC_DIRS = [str(Path(__file__).resolve().parents[1] / "src"),
            str(Path(__file__).resolve().parents[3] / "core" / "src")]


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@dataclass
class FakeCanvas:
    """Recorded traffic of the fake Canvas (``base_url``) and fake storage (``s3``) servers."""

    canvas_port: int = 0
    s3_port: int = 0
    s3_auth: list[str | None] = field(default_factory=list)
    s3_upload_body: bytes = b""
    confirm_methods: list[str] = field(default_factory=list)
    requests: list[tuple[str, str]] = field(default_factory=list)
    bodies: dict[str, str] = field(default_factory=dict)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.canvas_port}"

    @property
    def s3_url(self) -> str:
        return f"http://127.0.0.1:{self.s3_port}"


def _handlers(state: FakeCanvas):
    class S3(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state.s3_auth.append(self.headers.get("Authorization"))
            if self.path.startswith("/download/lab1.pdf"):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(PDF_BYTES)))
                self.end_headers()
                self.wfile.write(PDF_BYTES)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            state.s3_auth.append(self.headers.get("Authorization"))
            state.s3_upload_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path == "/s3-upload":
                self.send_response(303)
                self.send_header("Location", f"{state.base_url}/api/v1/files/777/create_success")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/s3-upload-hostile":
                self.send_response(303)
                self.send_header("Location", f"{state.s3_url}/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    class Canvas(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _authed(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {SECRET_TOKEN}"

        def _json(self, code: int, obj, headers=None):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> str:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8", "replace")
            state.bodies[f"{self.command} {self.path}"] = raw
            return raw

        def do_GET(self):
            state.requests.append(("GET", self.path))
            if not self._authed():
                self._json(401, {"errors": [{"message": f"Invalid token {SECRET_TOKEN}"}]})
                return
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            route = parsed.path
            if route == "/api/v1/users/self":
                self._json(200, {"id": 4242, "name": "Test Student"})
            elif route == "/api/v1/courses":
                if (qs.get("page") or ["1"])[0] == "1":
                    self._json(200, [{"id": 1001, "name": "Course A", "inc": qs.get("include[]", []),
                                      "per_page": qs.get("per_page", [])}],
                               {"Link": f'<{state.base_url}/api/v1/courses?page=2>; rel="next"'})
                else:
                    self._json(200, [{"id": 1002, "name": "Course B"}])
            elif route == "/api/v1/many":
                page = int((qs.get("page") or ["1"])[0])
                self._json(200, [{"page": page}], {"Link": f'<{state.base_url}/api/v1/many?page={page + 1}>; rel="next"'})
            elif route == "/api/v1/hostile-link":
                self._json(200, [{"id": 1}], {"Link": f'<{state.s3_url}/download/lab1.pdf>; rel="next"'})
            elif route == "/api/v1/echo-secret":
                self._json(500, {"error": f"upstream leak Bearer {SECRET_TOKEN} raw={SECRET_TOKEN}"})
            elif route == "/api/v1/files/301":
                self._json(200, {"id": 301, "filename": "lab1.pdf", "display_name": "Lab 1.pdf",
                                 "url": f"{state.base_url}/api/v1/files/301/redir"})
            elif route == "/api/v1/files/301/redir":
                self.send_response(302)
                self.send_header("Location", f"{state.s3_url}/download/lab1.pdf?sig=abc")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif route == "/api/v1/files/777/create_success":
                state.confirm_methods.append("GET")
                self._json(200, {"id": 777, "display_name": "fixed.pdf", "filename": "fixed.pdf", "size": 17,
                                 "content-type": "application/pdf",
                                 "url": f"{state.base_url}/files/777/download?verifier=SHOULD_NOT_LEAK"})
            elif route == "/api/v1/courses/1001/external_tools/sessionless_launch":
                self._json(200, {"id": 77, "name": "Example Tool", "query": qs,
                                 "url": "https://canvas.example.invalid/courses/1001/external_tools/77?one_time=SECRET_LTI"})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            state.requests.append(("POST", self.path))
            if not self._authed():
                self._json(401, {"error": "unauthorized"})
                return
            raw = self._body()
            if self.path in ("/api/v1/folders/55/files", "/api/v1/folders/56/files"):
                form = urllib.parse.parse_qs(raw)
                target = "/s3-upload" if self.path.endswith("55/files") else "/s3-upload-hostile"
                self._json(200, {"upload_url": f"{state.s3_url}{target}",
                                 "upload_params": {"key": "uploads/fixed.pdf", "policy": "abc",
                                                   "on_dup": (form.get("on_duplicate") or [""])[0]},
                                 "file_param": "file"})
            elif self.path == "/api/v1/files/777/create_success":
                state.confirm_methods.append("POST")
                self._json(405, {"error": "303 confirmation must be GET"})
            elif self.path == "/api/graphql":
                payload = json.loads(raw)
                self._json(200, {"data": {"postAssignmentGrades": {"progress": {"id": "p9"}}},
                                 "echo_vars": payload.get("variables"), "echo_query": payload.get("query")})
            elif self.path == "/api/v1/courses/1001/discussion_topics":
                self._json(200, {"created": json.loads(raw)})
            else:
                self._json(404, {"error": "not found"})

        def do_PUT(self):
            state.requests.append(("PUT", self.path))
            if not self._authed():
                self._json(401, {"error": "unauthorized"})
                return
            raw = self._body()
            if self.path == "/api/v1/courses/1001/assignments/10/submissions/99":
                form = urllib.parse.parse_qs(raw)
                self._json(200, {"graded": True, "grade": (form.get("submission[posted_grade]") or [""])[0]})
            else:
                self._json(404, {"error": "not found"})

        def do_DELETE(self):
            state.requests.append(("DELETE", self.path))
            if not self._authed():
                self._json(401, {"error": "unauthorized"})
                return
            if self.path == "/api/v1/courses/1001/assignments/10/submissions/99/comments/5":
                self._json(200, {"deleted": 5})
            else:
                self._json(404, {"error": "not found"})

    return Canvas, S3


@pytest.fixture
def fake_canvas() -> Iterator[FakeCanvas]:
    state = FakeCanvas()
    canvas_handler, s3_handler = _handlers(state)
    servers = [_Server(("127.0.0.1", 0), canvas_handler), _Server(("127.0.0.1", 0), s3_handler)]
    state.canvas_port = servers[0].server_address[1]
    state.s3_port = servers[1].server_address[1]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for thread in threads:
        thread.start()
    try:
        yield state
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point HOME, the token store and the download root at a private temp tree."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CANVAS_API_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("CANVAS_API_DOWNLOAD_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("CANVAS_API_ALLOW_INSECURE_LOCALHOST", "1")
    monkeypatch.delenv("CANVAS_TOKEN", raising=False)
    return home


@pytest.fixture
def enrolled(isolated_home: Path, fake_canvas: FakeCanvas, tmp_path: Path) -> Path:
    """Store the secret token for the fake server without live verification; return the store dir."""
    from mpcanvas.client import save_token

    cfg = tmp_path / "cfg"
    save_token(SECRET_TOKEN, base_url=fake_canvas.base_url, config_dir=cfg, verify=False)
    return cfg


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONPATH"] = os.pathsep.join(SRC_DIRS)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


@pytest.fixture
def kit() -> SimpleNamespace:
    """Shared constants: the fake token, served PDF bytes, child-process env factory and interpreter."""
    return SimpleNamespace(token=SECRET_TOKEN, pdf=PDF_BYTES, env=_subprocess_env, python=sys.executable)
