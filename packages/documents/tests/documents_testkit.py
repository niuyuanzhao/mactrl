"""Shared isolated helpers for the documents package tests: configs, loopback servers, generated PDFs."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from tornado import httpclient, httpserver, netutil

from mpworkspace.app import close_workspace_app
from mpworkspace.config import WorkspaceConfig

FETCH = {"Sec-Fetch-Site": "same-origin"}


def make_config(root: Path, **extra: Any) -> WorkspaceConfig:
    """Create docs/state/cache directories under root and return a WorkspaceConfig for them."""
    for name in ("docs", "state", "cache"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return WorkspaceConfig(docs_root=root / "docs", state_dir=root / "state", cache_dir=root / "cache",
                           allowed_origins=set(), **extra)


@asynccontextmanager
async def serve_app(app):
    """Serve a workspace app on an ephemeral loopback port; yields (client, base_url)."""
    sockets = netutil.bind_sockets(0, "127.0.0.1")
    port = sockets[0].getsockname()[1]
    server = httpserver.HTTPServer(app, max_body_size=80 * 1024 * 1024)
    server.add_sockets(sockets)
    client = httpclient.AsyncHTTPClient(force_instance=True)
    try:
        yield client, f"http://127.0.0.1:{port}"
    finally:
        client.close()
        server.stop()
        await server.close_all_connections()
        close_workspace_app(app)


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(pages: list[list[tuple[float, float, int, str]]], *, width: int = 612, height: int = 792,
              drawings: dict[int, str] | None = None) -> bytes:
    """Write a minimal Helvetica PDF; each page lists (x, y, size, text) with y measured from the bottom."""
    objects: list[bytes] = []
    count = len(pages)
    page_ids = [4 + 2 * i for i in range(count)]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(("<< /Type /Pages /Kids [" + " ".join(f"{pid} 0 R" for pid in page_ids)
                    + f"] /Count {count} >>").encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for index, lines in enumerate(pages):
        content = "".join(f"BT /F1 {size} Tf {x} {y} Td ({_escape(text)}) Tj ET\n" for x, y, size, text in lines)
        content += (drawings or {}).get(index + 1, "")
        data = content.encode("latin-1")
        objects.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
                        f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_ids[index] + 1} 0 R >>").encode())
        objects.append(f"<< /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def paper_pdf(page_count: int = 6, *, stamp_page: int | None = 1, wide_figure_page: int | None = 3) -> bytes:
    """Multi-page paper with a running header, page-number footer, body text, an edge stamp, and a wide figure."""
    pages = []
    drawings: dict[int, str] = {}
    for number in range(1, page_count + 1):
        lines = [(72, 750, 10, "Journal of Isolated Tests  Vol. 7")]
        lines += [(72, 640 - 14 * row, 11, f"Body line {row} of page {number}: lorem ipsum dolor sit amet")
                  for row in range(30)]
        lines.append((290, 40, 10, f"Page {number}"))
        if number == stamp_page:
            lines.append((14, 400, 9, "arXiv:0000.00000"))
        if number == wide_figure_page:
            drawings[number] = "0 0 0 RG 4 w 60 120 m 590 120 l S 60 120 m 60 200 l S 590 120 m 590 200 l S\n"
        pages.append(lines)
    return build_pdf(pages, drawings=drawings)
