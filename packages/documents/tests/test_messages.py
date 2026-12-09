"""User-facing messages keep the legacy text verbatim on every path (catalog plus per-path pins)."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import re
import sys
import zipfile
from pathlib import Path

import pytest

from documents_testkit import FETCH, make_config, serve_app
from mpcore.process import ProcessResult
from mpdocuments import icloud
from mpdocuments.bundle import DocumentsBundle
from mpdocuments.catalog import message
from mpdocuments.conversion import ConversionError, DocumentConverter
from mpdocuments.figures import FigureCache
from mpdocuments.live_ops import ExportZipStore, LiveOpError
from mpdocuments.paste import ClipboardImagePaster, validate_paste
from mpdocuments.preview import DocumentPreview, PreviewError
from mpworkspace.app import create_workspace_app


def _result(argv, *, code=0, timed_out=False, stderr=b""):
    return ProcessResult(argv=list(argv), returncode=None if timed_out else code, stdout=b"", stderr=stderr,
                         timed_out=timed_out, duration_ms=1.0)


def test_hook_notes_are_legacy_text() -> None:
    assert icloud.format_hook_context({"over_budget": True}, "/r/src/") == (
        "注意：目录 `src` 下待检索的 iCloud 云端占位符超过自动拉取预算（单次目录上限 128 个文件 / 16 MB），未批量下载。"
        "若部分文件出现 EDEADLK / os error 11，请缩小 path 到具体子目录、加上 glob（如 *.tex / *.py），"
        "或直接 Read 目标单文件，即可自动从 iCloud 拉取。")
    assert icloud.format_hook_context({"skipped_reason": "too_large", "size": 100 * 1024 * 1024,
                                       "max_bytes": 64 * 1024 * 1024}, "/r/big.pdf") == \
        "注意：`big.pdf` 位于 iCloud 且体积约 100.0 MB（超过单次自动拉取上限 64 MB），未自动下载。"
    assert icloud.format_hook_context({"error": "x"}, "/r/a.md") == "注意：自动从 iCloud 拉取 `a.md` 失败：x"
    assert icloud.format_hook_context({"errors": ["a: e1", "b: e2"]}, "/r") == "注意：部分 iCloud 文件自动拉取失败（a: e1; b: e2）。"
    assert icloud.format_hook_context({"ok": True}, "/r/a.md") == ""


def test_icloud_fetch_errors_are_legacy_text(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="^下载线程的策略为 .*，而非 ON$"):
        icloud.fetch(__file__)
    assert message("icloud.download_timeout", seconds=40) == "iCloud 下载超时（>40s）"
    assert message("icloud.batch_timeout", seconds=40, done=1, total=3) == "iCloud 批量拉取超时（>40s，已完成 1/3）"
    assert message("icloud.still_placeholder") == "iCloud 下载未完成：读取后文件仍是占位符"
    slow = tmp_path / "slow.pdf"
    slow.write_bytes(b"x")

    def stat_fn(path: str):
        st = os.stat(path)
        return type("S", (), {"st_mode": st.st_mode, "st_size": st.st_size, "st_flags": icloud.SF_DATALESS})()

    def fetch_fn(path: str):
        import time
        time.sleep(0.3)
        return 0.3, 1

    fetcher = icloud.ICloudFetcher(fetch_fn=fetch_fn, stat_fn=stat_fn, initializer=None)
    try:
        assert fetcher.ensure_local(slow, timeout=0.05) == "此文件位于 iCloud，未能下载：iCloud 下载超时（>0s）\n"
        assert fetcher.materialize_file(str(slow), timeout=0.05)["error"] == "iCloud 下载超时（>0s）"
    finally:
        fetcher.close()


def test_hook_route_timeout_note_is_legacy_text(tmp_path: Path) -> None:
    config = make_config(tmp_path.resolve())
    target = config.docs_root / "late.md"
    target.write_text("x", encoding="utf-8")

    class Stuck(icloud.ICloudFetcher):
        def dataless(self, path) -> bool:
            return True

        def materialize_for_tool(self, *args, **kwargs):
            raise TimeoutError

    bundle = DocumentsBundle.from_workspace_config(config, fetcher=Stuck(initializer=None),
                                                   icloud_roots=[config.docs_root])
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": str(target)}}

    async def run() -> None:
        app = create_workspace_app(config, bundles=(bundle,))
        async with serve_app(app) as (http, base):
            resp = await http.fetch(base + "/api/icloud/hook", method="POST", body=json.dumps(payload).encode(),
                                    raise_error=False)
            assert json.loads(resp.body)["hookSpecificOutput"]["additionalContext"] == \
                "注意：自动从 iCloud 拉取 `late.md` 失败：iCloud 下载超时（>40s）"

    asyncio.run(run())


def test_conversion_and_epub_messages_are_legacy_text(tmp_path: Path) -> None:
    (tmp_path / "a.docx").write_bytes(b"x")
    (tmp_path / "n.ipynb").write_text("{}", encoding="utf-8")
    missing = DocumentConverter(tmp_path, tmp_path / "c1", soffice=None, sandbox=False,
                                runner=lambda argv, **k: _result(argv))
    missing._soffice = ""
    import mpdocuments.conversion as conversion
    original = conversion._find_soffice
    conversion._find_soffice = lambda: None
    try:
        with pytest.raises(ConversionError) as caught:
            missing.convert("a.docx", "office_pdf")
    finally:
        conversion._find_soffice = original
    assert str(caught.value) == '未找到 LibreOffice(soffice)：Brewfile 中的 cask "libreoffice" 是否已安装？'
    nb_timeout = DocumentConverter(tmp_path, tmp_path / "c2", nbconvert=["nbc"], sandbox=False,
                                   runner=lambda argv, **k: _result(argv, timed_out=True))
    with pytest.raises(ConversionError, match="^nbconvert 超时（60s）$"):
        nb_timeout.convert("n.ipynb", "notebook_html")
    nb_failed = DocumentConverter(tmp_path, tmp_path / "c3", nbconvert=["nbc"], sandbox=False,
                                  runner=lambda argv, **k: _result(argv, code=2, stderr=b"boom"))
    with pytest.raises(ConversionError, match="^nbconvert 失败（rc=2）：boom$"):
        nb_failed.convert("n.ipynb", "notebook_html")
    (tmp_path / "p.mhtml").write_text("MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nhello\r\n", encoding="utf-8")
    with pytest.raises(ConversionError, match="^MHTML 中没有 HTML 部分$"):
        DocumentConverter(tmp_path, tmp_path / "c4").convert("p.mhtml", "mhtml_html")

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "cloud.epub").write_bytes(b"PK not really")
    with zipfile.ZipFile(docs / "empty.epub", "w") as archive:
        archive.writestr("x.txt", "no package")
    preview = DocumentPreview(docs, tmp_path / "c5", converter=DocumentConverter(docs, tmp_path / "c5"),
                              fetcher=icloud.ICloudFetcher(initializer=None),
                              figure_cache=FigureCache(docs.resolve(), tmp_path / "c5"))
    for name, text in (("cloud.epub", "此书尚未从 iCloud 下载完成，请稍后再试\n"), ("empty.epub", "EPUB 解析失败：ValueError\n")):
        with pytest.raises(PreviewError) as error:
            preview.file_variant(name, as_pdf=False)
        assert (error.value.status, error.value.reason) == (415, text)


def test_paste_and_export_messages_are_legacy_text(tmp_path: Path) -> None:
    with pytest.raises(LiveOpError) as no_terminal:
        validate_paste(b"x", terminal_alive=False)
    assert (no_terminal.value.status_code, no_terminal.value.detail) == (409, "终端未连接，请先打开终端")
    with pytest.raises(LiveOpError) as empty:
        validate_paste(b"", terminal_alive=True)
    assert (empty.value.status_code, empty.value.code) == (400, "empty")
    failing = ClipboardImagePaster(tmp_path, runner=lambda argv, **k: _result(argv, code=1))
    with pytest.raises(LiveOpError) as helper:
        failing.helper_path()
    assert helper.value.detail == "pbimage 编译不可用（需要 Xcode 命令行工具）"
    assert message("paste.ctrl_v_failed", error="broken pipe") == "发送 Ctrl+V 失败：broken pipe"
    store = ExportZipStore(max_total_bytes=4)
    with pytest.raises(LiveOpError) as large:
        store.create([{"path": "a.md", "text": "12345"}])
    assert (large.value.status_code, large.value.code) == (400, "too_large")
    assert message("export.too_large", max_mb=50) == "超过 50MB"


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_probe_catalog_fragments_exist_in_legacy_sources() -> None:
    workspace = Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "workspace"
    pieces: list[str] = []
    for name in ("server.py", "icloud.py", "docview.py"):
        for node in ast.walk(ast.parse((workspace / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                pieces.append("\x00".join(v.value if isinstance(v, ast.Constant) else "" for v in node.values))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                pieces.append(node.value)
    corpus = "\x01".join(pieces)
    catalog = json.loads((Path(sys.modules["mpdocuments.catalog"].__file__).with_name("messages.json"))
                         .read_text(encoding="utf-8"))["messages"]
    # mhtml.timeout / mhtml.failed exist only because the rewrite runs MHTML unpacking in an isolated subprocess.
    subprocess_only_keys = frozenset({"mhtml.timeout", "mhtml.failed"})
    for key, template in catalog.items():
        if key in subprocess_only_keys:
            continue
        for fragment in re.split(r"\{[^}]*\}", template):
            if fragment.strip():
                assert fragment in corpus, (key, fragment)
    # The hook notes render exactly like the legacy implementation.
    spec = importlib.util.spec_from_file_location("legacy_icloud", workspace / "icloud.py")
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    for result in ({"over_budget": True}, {"skipped_reason": "too_large", "size": 70 * 1024 * 1024},
                   {"error": "offline"}, {"errors": ["a", "b", "c", "d"]}, {"ok": True}):
        assert icloud.format_hook_context(result, "/x/y.tex") == legacy.format_hook_context(result, "/x/y.tex")
