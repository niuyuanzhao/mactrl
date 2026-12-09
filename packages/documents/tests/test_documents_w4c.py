"""Regression tests for consolidation workstream W4c (S-36 qpdf exit code 3, S-41 documents routes)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

from documents_testkit import FETCH, make_config, paper_pdf, serve_app
from mpcore.process import ProcessResult
from mpdocuments.bundle import DocumentsBundle
from mpdocuments.live_ops import extract_pdf_figboxes
from mpworkspace.app import close_workspace_app, create_workspace_app


def _sample_qpdf_payloads() -> tuple[bytes, bytes, bytes]:
    stream_bytes = b"q 240 0 0 160 120 400 cm /Im1 Do Q\n"
    pass1 = json.dumps({
        "pages": [{"pageposfrom1": 1, "object": "3 0 R", "contents": ["4 0 R"]}],
        "qpdf": [
            {},
            {
                "obj:3 0 R": {
                    "value": {
                        "/MediaBox": [0, 0, 600, 800],
                        "/Resources": {"/XObject": {"/Im1": "5 0 R"}},
                    },
                },
                "obj:5 0 R": {
                    "stream": {"dict": {"/Subtype": "/Image", "/Width": 240, "/Height": 160}},
                },
            },
        ],
    }).encode("utf-8")
    pass2 = json.dumps({
        "qpdf": [
            {},
            {
                "obj:4 0 R": {
                    "stream": {"data": base64.b64encode(stream_bytes).decode("ascii")},
                },
            },
        ],
    }).encode("utf-8")
    return pass1, pass2, stream_bytes


def test_s36_extract_pdf_figboxes_accepts_qpdf_exit_code_3_in_pass1_and_pass2(tmp_path: Path) -> None:
    pdf = tmp_path / "warn.pdf"
    pdf.write_bytes(paper_pdf(1))
    pass1, pass2, _ = _sample_qpdf_payloads()
    seen_calls: list[list[str]] = []

    def warn_runner(argv, *, cwd, timeout):
        seen_calls.append(list(argv))
        if "--json-stream-data=inline" in argv:
            return ProcessResult(argv=list(argv), returncode=3, stdout=pass2, stderr=b"WARNING: repaired xref",
                                 timed_out=False, duration_ms=1.0)
        return ProcessResult(argv=list(argv), returncode=3, stdout=pass1, stderr=b"WARNING: repaired xref",
                             timed_out=False, duration_ms=1.0)

    res = extract_pdf_figboxes(tmp_path, "warn.pdf", runner=warn_runner)
    assert res == {"ok": True, "boxes": [{"page": 1, "left": 20.0, "top": 30.0, "width": 40.0, "height": 20.0}]}
    assert len(seen_calls) == 2


def test_s36_extract_pdf_figboxes_accepts_qpdf_exit_code_3_in_single_object_fallback(tmp_path: Path) -> None:
    pdf = tmp_path / "warn-fallback.pdf"
    pdf.write_bytes(paper_pdf(1))
    pass1, _, stream_bytes = _sample_qpdf_payloads()

    def fallback_warn_runner(argv, *, cwd, timeout):
        if "--json-stream-data=inline" in argv:
            # Force fallback to --show-object by returning exit code 2 on the batch pass.
            return ProcessResult(argv=list(argv), returncode=2, stdout=b"", stderr=b"batch error",
                                 timed_out=False, duration_ms=1.0)
        if any(a.startswith("--show-object=") for a in argv):
            return ProcessResult(argv=list(argv), returncode=3, stdout=stream_bytes, stderr=b"WARNING: minor",
                                 timed_out=False, duration_ms=1.0)
        return ProcessResult(argv=list(argv), returncode=3, stdout=pass1, stderr=b"WARNING: minor",
                             timed_out=False, duration_ms=1.0)

    res = extract_pdf_figboxes(tmp_path, "warn-fallback.pdf", runner=fallback_warn_runner)
    assert res == {"ok": True, "boxes": [{"page": 1, "left": 20.0, "top": 30.0, "width": 40.0, "height": 20.0}]}


def test_s36_extract_pdf_figboxes_still_rejects_qpdf_exit_code_2(tmp_path: Path) -> None:
    pdf = tmp_path / "broken.pdf"
    pdf.write_bytes(paper_pdf(1))
    pass1, _, _ = _sample_qpdf_payloads()

    def err_runner(argv, *, cwd, timeout):
        return ProcessResult(argv=list(argv), returncode=2, stdout=pass1, stderr=b"ERROR: damaged",
                             timed_out=False, duration_ms=1.0)

    assert extract_pdf_figboxes(tmp_path, "broken.pdf", runner=err_runner) == {"ok": False, "why": "error", "boxes": []}


def test_s41_documents_routes_all_have_optional_trailing_slash(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    bundle = DocumentsBundle.from_workspace_config(config)
    app = create_workspace_app(config, bundles=(bundle,))
    try:
        patterns = [rule.matcher.regex.pattern for rule in app.default_router.rules[0].target.rules]
        non_wildcard_routes = (
            "/api/tr/cache",
            "/api/tr/source-gen",
            "/api/translate",
            "/api/figbox",
            "/api/figvec",
            "/api/pagesvg",
            "/api/furniture",
            "/api/texbuild",
            "/api/view",
            "/api/export/zip",
            "/api/export/get",
            "/api/paste/image",
            "/api/icloud/hook",
        )
        for route in non_wildcard_routes:
            assert any(f"{route}/?" in pat for pat in patterns), f"Missing optional /? for {route}"
        assert any("/api/raw/([^/]+)/(.*)" in pat for pat in patterns)
    finally:
        close_workspace_app(app)

    async def check_http() -> None:
        app2 = create_workspace_app(config, bundles=(DocumentsBundle.from_workspace_config(config),))
        async with serve_app(app2) as (http, base):
            # Spot-check trailing slash requests do not return 404.
            for method, path, body, headers in (
                ("GET", "/api/tr/cache/", None, FETCH),
                ("GET", "/api/tr/source-gen/?src=a.pdf", None, FETCH),
                ("GET", "/api/pagesvg/", None, FETCH),
                ("GET", "/api/furniture/", None, FETCH),
                ("POST", "/api/figbox/", b"{}", {**FETCH, "Content-Type": "application/json"}),
                ("POST", "/api/figvec/", b"{}", {**FETCH, "Content-Type": "application/json"}),
                ("POST", "/api/texbuild/", b"{}", {**FETCH, "Content-Type": "application/json"}),
                ("POST", "/api/view/", b"{}", {**FETCH, "Content-Type": "application/json"}),
                ("POST", "/api/export/zip/", b"{}", {**FETCH, "Content-Type": "application/json"}),
                ("POST", "/api/paste/image/", b"", {**FETCH, "Content-Type": "image/png"}),
                ("POST", "/api/icloud/hook/", b"{}", {"Content-Type": "application/json"}),
            ):
                resp = await http.fetch(base + path, method=method, body=body, headers=headers, raise_error=False)
                assert resp.code != 404, (method, path, resp.code)

    asyncio.run(check_http())
