"""Real Edge preview parity, using only the ephemeral Workspace and its fixtures."""
from __future__ import annotations

from io import BytesIO
import json
import re
import shutil
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest

from _edge_harness import _pdf, expect_terminal_connected


_TITLE = '[data-role="preview-title"]'
_RENDERED = '[data-role="preview-rendered"]'
_RELOAD = '[data-action="preview-reload"]'
_ACTIVE = re.compile(r"\bis-active\b")
_ALERT = re.compile(r"\bis-alert\b")


def _multi_pdf(*texts):
    from pypdf import PdfReader, PdfWriter

    # The harness makes real one-page Helvetica PDFs; pypdf assembles a page tree
    # without replacing the harness's text streams with a test-only renderer.
    out = BytesIO()
    with PdfWriter() as writer:
        for text in texts:
            writer.append(PdfReader(BytesIO(_pdf(text))))
        writer.write(out)
    return out.getvalue()


def _file(page, rel):
    return page.locator(f'#files-pane button[data-rel="{rel}"]')


def _request_for(event, endpoint, **query):
    url = urlsplit(event.url)
    args = parse_qs(url.query)
    return url.path == endpoint and all(args.get(key) == [str(value)] for key, value in query.items())


def _show_pdf(page, name, count):
    from playwright.sync_api import expect

    _file(page, name).click()
    expect(page.locator(_TITLE)).to_have_text(name)
    expect(page.locator('[data-role="preview-pages"]')).to_have_text(f"{count} 页")
    expect(page.locator(".pv-pages .pdfpg")).to_have_count(count)


def _decoded_image(page, number, scheme):
    selector = f'.pv-pages .pdfpage[data-page="{number}"]'
    page.wait_for_function("""([selector, prefix]) => {
        const img = document.querySelector(selector);
        return img?.getAttribute('src')?.startsWith(prefix) && img.complete && img.naturalWidth > 0;
    }""", arg=[selector, scheme])
    return page.locator(selector)


def test_pvcopy_real_pdf_text_layer_aligns_with_ink_and_copies_selection(edge_workspace):
    from playwright.sync_api import expect

    first = "Edge PDF page one selectable text"
    second = "Page two has different visible text"
    # The explainer owns the production selection Copy button. The harness
    # redirects that button's actual clipboard write away from the OS pasteboard.
    with edge_workspace(enable=("documents", "explainer")) as ws:
        (ws.docs / "selectable.pdf").write_bytes(_multi_pdf(first, second))
        page = ws.open_page()
        with page.expect_response(lambda r: urlsplit(r.url).path.endswith("/pdf_viewer.mjs")) as viewer:
            _show_pdf(page, "selectable.pdf", 2)
        assert viewer.value.status == 200
        _decoded_image(page, 1, "/api/pagesvg?")
        one = page.locator('.pdfpg[data-n="1"] .textLayer span').filter(has_text=re.compile(f"^{first}$"))
        two = page.locator('.pdfpg[data-n="2"] .textLayer span').filter(has_text=re.compile(f"^{second}$"))
        expect(one).to_be_visible()
        expect(two).to_be_visible()
        ink = one.evaluate("""span => {
            const img = span.closest('.pdfpg').querySelector('img');
            const ref = img.getBoundingClientRect();
            const box = span.getBoundingClientRect();
            const canvas = document.createElement('canvas');
            canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, canvas.width, canvas.height);
            ctx.drawImage(img, 0, 0);
            const sx = canvas.width / ref.width, sy = canvas.height / ref.height;
            const w = Math.ceil(box.width * sx), h = Math.ceil(box.height * sy);
            function darkRatio(yShift) {
                if (w <= 0 || h <= 0) return 0;
                const {data} = ctx.getImageData(Math.floor((box.left - ref.left) * sx),
                    Math.floor((box.top - ref.top + yShift) * sy), w, h);
                let dark = 0;
                for (let i = 0; i < data.length; i += 4) {
                    if (data[i] < 160 && data[i + 1] < 160 && data[i + 2] < 160) dark++;
                }
                return dark / (w * h);
            }
            return {width: box.width, height: box.height, ink: darkRatio(0), blank: darkRatio(ref.height * .3)};
        }""")
        assert ink["width"] > 30 and ink["height"] > 2, ink
        assert ink["ink"] > .04 and ink["ink"] > 3 * ink["blank"], ink

        # Drag from two real caret positions within the span, not from an injected Range selection.
        start, end, y = one.evaluate("""span => {
            const node = span.firstChild;
            const caret = document.createRange();
            function x(offset) {
                caret.setStart(node, offset); caret.collapse(true);
                return caret.getBoundingClientRect().left;
            }
            const rect = span.getBoundingClientRect();
            return [x(1), x(node.length - 1), rect.top + rect.height / 2];
        }""")
        page.mouse.move(start, y)
        page.mouse.down()
        page.mouse.move(end, y, steps=12)
        page.mouse.up()
        assert page.evaluate("getSelection().toString()") == first[1:-1]
        page.locator('[data-action="ask-copy"]').click()
        assert page.evaluate("window.__edgeClipboard.writes") == [first[1:-1]]


def _crop_model(handler):
    # Only the vision model is a stub: the real /api/furniture handler still
    # rasterizes the PDF, resolves the body box, and returns its own crop result.
    if handler.command != "POST" or handler.path != "/v1/messages":
        handler.send_error(404)
        return
    request = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
    image, prompt = request["messages"][0]["content"]
    assert image["type"] == "image" and image["source"]["data"]
    if prompt["text"] == "Find the body rectangle.":
        result = {"body": {"left": 5, "top": 6, "right": 60, "bottom": 40}}
    else:
        assert prompt["text"].startswith("Rectangle: ")
        result = {"verdict": "content"}
    body = json.dumps({"content": [{"type": "text", "text": json.dumps(result)}]}).encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def test_pvzoom_scales_real_page_and_crop_calls_furniture(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("documents",), stub=_crop_model) as ws:
        (ws.docs / "zoom.pdf").write_bytes(_multi_pdf("Wide body on the first page", "Wide body on the next page"))
        page = ws.open_page()
        _show_pdf(page, "zoom.pdf", 2)
        image = _decoded_image(page, 1, "/api/pagesvg?")
        pages = page.locator(".pv-pages")
        zoom = page.locator('[data-role="preview-zoom"]')
        expect(zoom).to_have_text("100%")
        fit = image.bounding_box()["width"]
        assert fit == pytest.approx(pages.evaluate("el => el.clientWidth"), abs=1)
        for direction, glyph, label, factor in (("in", "＋", "125%", 1.25), ("out", "−", "100%", 1),
                                                ("out", "−", "80%", .8), ("in", "＋", "100%", 1)):
            button = page.locator(f'[data-action="preview-zoom-{direction}"]')
            expect(button).to_have_text(glyph)
            button.click()
            expect(zoom).to_have_text(label)
            assert image.bounding_box()["width"] == pytest.approx(fit * factor, abs=1)
            assert pages.evaluate("el => el.scrollWidth > el.clientWidth") == (factor > 1)

        crop = page.locator('[data-action="preview-crop"]')
        expect(crop).to_have_attribute("aria-pressed", "false")
        requests = []
        page.on("request", lambda req: requests.append(req) if _request_for(req, "/api/furniture") else None)
        with page.expect_response(lambda r: _request_for(r, "/api/furniture", path="zoom.pdf", pages=2)) as result:
            crop.click()
        assert result.value.status == 200
        assert result.value.request.method == "GET"
        x, y, width, height = result.value.json()["box"]
        assert x > 0 and y > 0 and 0 < width < .9 and 0 < height < .9
        expect(crop).to_have_class(_ACTIVE)
        expect(crop).to_have_attribute("aria-pressed", "true")
        page.mouse.move(0, 0)  # Read the resting active color, not the hover color.
        # Active preview tools use the accent fill since the 1:1 UI restore (cc08dbf, preview.css).
        expect(crop).to_have_css("background-color", "rgb(34, 221, 102)")
        assert image.bounding_box()["width"] == pytest.approx(fit / width, abs=2)
        crop.click()
        expect(crop).not_to_have_class(_ACTIVE)
        expect(crop).to_have_attribute("aria-pressed", "false")
        assert image.bounding_box()["width"] == pytest.approx(fit, abs=1)
        assert len(requests) == 1


def test_pvcollapse_reclaims_grid_and_reflows_terminal_across_reload(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("documents", "explainer")) as ws:
        page = ws.open_page((1920, 900))
        main, term = page.locator("#ws-main"), page.locator("#terminal-pane")
        body, screen = page.locator("body"), term.locator("#terminal-main-viewport .xterm-screen")
        expect_terminal_connected(page)
        expect(screen).to_be_visible()
        page.locator("#toggle-explainer").click()
        expect(page.locator("#explainer-panel")).to_be_visible()
        # Collapse after a real splitter drag, when an inline width could win
        # over the hidden pane rules and leave a phantom grid track.
        gutter = page.locator("#gutter-preview")
        preview = page.locator("#preview-pane")
        before = preview.bounding_box()["width"]
        rect = gutter.bounding_box()
        x, y = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] - 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - 40, y, steps=5)
        page.mouse.up()
        expect(preview).to_be_visible()
        assert preview.bounding_box()["width"] == pytest.approx(before + 40, abs=1)
        controls = [("files", "files", "#files-pane", "#gutter-files", "filesoff"),
                    ("explainer", "ex", "#explainer-panel", "#gutter-explain", "exoff"),
                    ("preview", "pv", "#preview-pane", "#gutter-preview", "pvoff")]
        widths = {}
        for toggle, flag, pane_id, gutter_id, _ in controls:
            pane, handle = page.locator(pane_id), page.locator(gutter_id)
            widths[flag] = pane.bounding_box()["width"]
            prior = term.bounding_box()["width"]
            gap = handle.bounding_box()["width"]
            prior_grid = screen.bounding_box()["width"]
            button = page.locator(f"#toggle-{toggle}")
            button.click()
            expect(body).to_have_class(re.compile(rf"\b{flag}-off\b"))
            expect(button).to_have_attribute("aria-pressed", "false")
            expect(pane).to_be_hidden()
            expect(handle).to_be_hidden()
            assert term.bounding_box()["width"] == pytest.approx(prior + widths[flag] + gap, abs=1)
            page.wait_for_function("prior => document.querySelector('#terminal-main-viewport .xterm-screen').offsetWidth > prior", arg=prior_grid)

        assert term.bounding_box()["width"] == pytest.approx(main.bounding_box()["width"], abs=1)
        page.reload()
        expect_terminal_connected(page)
        expect(page.locator("#toggle-explainer")).to_be_visible()
        for _, flag, pane_id, gutter_id, key in controls:
            expect(body).to_have_class(re.compile(rf"\b{flag}-off\b"))
            expect(page.locator(pane_id)).to_be_hidden()
            expect(page.locator(gutter_id)).to_be_hidden()
            assert page.evaluate("key => localStorage.getItem(key)", key) == "1"
        assert term.bounding_box()["width"] == pytest.approx(main.bounding_box()["width"], abs=1)
        for toggle, flag, pane_id, gutter_id, key in reversed(controls):
            button, pane = page.locator(f"#toggle-{toggle}"), page.locator(pane_id)
            button.click()
            expect(body).not_to_have_class(re.compile(rf"\b{flag}-off\b"))
            expect(button).to_have_attribute("aria-pressed", "true")
            expect(pane).to_be_visible()
            expect(page.locator(gutter_id)).to_be_visible()
            assert pane.bounding_box()["width"] == pytest.approx(widths[flag], abs=1)
            assert page.evaluate("key => localStorage.getItem(key)", key) == "0"


def _scroll_pdf(page, number):
    page.locator(_RENDERED).evaluate("""(scroller, number) => {
        const target = scroller.querySelector(`.pdfpg[data-n="${number}"]`);
        scroller.scrollTop += target.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    }""", number)


def test_memwindow_mobile_evicts_pdf_images_and_text_then_remounts(edge_workspace):
    from playwright.sync_api import expect

    total = 16
    with edge_workspace(enable=("documents",)) as ws:
        (ws.docs / "mobile.pdf").write_bytes(_multi_pdf(*(f"Mobile PDF numbered page {n:02}" for n in range(1, total + 1))))
        page = ws.open_mobile_page((393, 700))
        page.locator('#tabs [data-pane="files"]').click()
        _show_pdf(page, "mobile.pdf", total)
        expect(page.locator("#ws-main")).to_have_attribute("data-pane", "preview")
        expect(page.locator("#terminal-pane")).to_be_hidden()
        expect(page.locator("#preview-pane")).to_be_visible()
        assert page.evaluate("innerWidth") == 393
        frames = page.locator(".pv-pages .pdfpg")
        original_heights = frames.evaluate_all("frames => frames.map(f => f.getBoundingClientRect().height)")
        assert len(original_heights) == total and min(original_heights) > 100
        for number, evicted in ((1, total), (5, 1), (10, 5), (total, 10), (1, total)):
            _scroll_pdf(page, number)
            _decoded_image(page, number, "/api/pagesvg?")
            expect(page.locator(f'.pdfpg[data-n="{number}"] .textLayer')).to_have_text(f"Mobile PDF numbered page {number:02}")
            expect(page.locator(f'.pdfpg[data-n="{evicted}"] img[src]')).to_have_count(0)
            expect(page.locator(f'.pdfpg[data-n="{evicted}"] .textLayer')).to_have_count(0)
            # Inactive <img> elements are placeholders. Only an image with src
            # (or a mounted canvas/SVG) consumes a rendered-page slot.
            mounted = page.locator('.pv-pages :is(.pdfpage[src], canvas, svg)').count()
            assert 1 <= mounted <= 8, (number, mounted)
        assert frames.evaluate_all("frames => frames.map(f => f.getBoundingClientRect().height)") == original_heights


def _ink_halves(image):
    return image.evaluate("""img => {
        const canvas = document.createElement('canvas');
        canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
        const ctx = canvas.getContext('2d');
        ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(img, 0, 0);
        const half = Math.ceil(canvas.width / 2);
        return [[0, half], [half, canvas.width - half]].map(([left, width]) => {
            const {data} = ctx.getImageData(left, 0, width, Math.ceil(canvas.height / 4));
            for (let i = 0; i < data.length; i += 4) {
                if (data[i] < 150 && data[i + 1] < 150 && data[i + 2] < 150) return true;
            }
            return false;
        });
    }""")


def test_verpin_rejects_stale_page_and_renders_only_open_version_until_reload(edge_workspace):
    from playwright.sync_api import expect

    old_count, new_count = 8, 11
    name = "versions.pdf"

    def revised(number):
        return f"Revised PDF edition page {number} with a long right-side ink marker"

    with edge_workspace(enable=("documents",)) as ws:
        path = ws.docs / name
        path.write_bytes(_multi_pdf(*(f"Original PDF page {n}" for n in range(1, old_count + 1))))
        page = ws.open_page()
        with page.expect_response(lambda r: _request_for(r, "/api/file", path=name)) as opened:
            _show_pdf(page, name, old_count)
        old_ver = opened.value.headers["x-doc-ver"]
        assert old_ver
        reload = page.locator(_RELOAD)
        expect(reload).to_have_text("↺")
        expect(reload).not_to_have_class(_ALERT)
        first = _decoded_image(page, 1, "/api/pagesvg?")
        assert parse_qs(urlsplit(first.get_attribute("src")).query)["ver"] == [old_ver]
        tail = page.locator(f'.pdfpg[data-n="{old_count}"]')
        expect(tail.locator("img[src]")).to_have_count(0)
        update = ws.docs / "versions.updating"
        update.write_bytes(_multi_pdf(*(revised(n) for n in range(1, new_count + 1))))
        update.replace(path)
        with page.expect_response(lambda r: _request_for(r, "/api/pagesvg", path=name, page=old_count, ver=old_ver)) as stale:
            _scroll_pdf(page, old_count)
        assert stale.value.status == 409
        assert stale.value.json()["error"] == "changed"
        old_raster = _decoded_image(page, old_count, "blob:")
        assert _ink_halves(old_raster) == [True, False], "old-edition raster has missing or new-edition ink"
        expect(tail.locator(".textLayer")).to_have_text(f"Original PDF page {old_count}")
        expect(page.locator('[data-role="preview-pages"]')).to_have_text(f"{old_count} 页")
        expect(page.locator(_RENDERED)).not_to_contain_text("Revised PDF edition")
        expect(reload).to_have_class(_ALERT)
        with page.expect_response(lambda r: _request_for(r, "/api/file", path=name)) as reopened:
            reload.click()
        new_ver = reopened.value.headers["x-doc-ver"]
        assert new_ver and new_ver != old_ver
        expect(page.locator('[data-role="preview-pages"]')).to_have_text(f"{new_count} 页")
        expect(page.locator(".pv-pages .pdfpg")).to_have_count(new_count)
        expect(reload).not_to_have_class(_ALERT)
        _scroll_pdf(page, new_count)
        last = _decoded_image(page, new_count, "/api/pagesvg?")
        assert parse_qs(urlsplit(last.get_attribute("src")).query)["ver"] == [new_ver]
        assert _ink_halves(last) == [True, True], "new-edition ink marker is missing"
        expect(page.locator(f'.pdfpg[data-n="{new_count}"] .textLayer')).to_have_text(revised(new_count))
        expect(page.locator(_RENDERED)).not_to_contain_text("Original PDF page")


def _write_docx(path):
    with ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        </Types>""")
        z.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
        </Relationships>""")
        z.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:body><w:p><w:r><w:t>Office conversion sentinel</w:t></w:r></w:p></w:body>
        </w:document>""")


def test_officepreview_converted_docx_uses_pdf_and_downloads_original(edge_workspace):
    from playwright.sync_api import expect

    if not (shutil.which("soffice", path="/opt/homebrew/bin:/usr/bin:/bin")
            or shutil.which("/Applications/LibreOffice.app/Contents/MacOS/soffice")):
        pytest.skip("LibreOffice is required for the real conversion case")
    name = "meeting notes.docx"
    with edge_workspace(enable=("documents",)) as ws:
        _write_docx(ws.docs / name)
        page = ws.open_page()
        with page.expect_response(lambda r: _request_for(r, "/api/file", path=name, **{"as": "pdf"}),
                                  timeout=45000) as converted:
            _file(page, name).click()
        assert converted.value.status == 200, converted.value.text()
        assert converted.value.headers["content-type"] == "application/pdf"
        expect(page.locator(_TITLE)).to_have_text(name)
        expect(page.locator('[data-role="preview-pages"]')).to_have_text("1 页")
        _decoded_image(page, 1, "/api/pagesvg?")
        expect(page.locator(".pdfpg .textLayer")).to_have_text("Office conversion sentinel")
        download = page.locator('[data-role="preview-download"]')
        expect(download).to_be_visible()
        assert parse_qs(urlsplit(download.get_attribute("href")).query) == {"path": [name], "dl": ["1"]}


def test_officepreview_unavailable_converter_surfaces_its_502_reason(edge_workspace):
    from playwright.sync_api import expect

    name = "unavailable.docx"
    reason = "未找到 LibreOffice(soffice)：Brewfile 中的 cask \"libreoffice\" 是否已安装？"
    with edge_workspace(enable=("documents",)) as ws:
        _write_docx(ws.docs / name)
        page = ws.open_page()
        # Force exactly the documented converter failure, regardless of whether
        # LibreOffice is installed. All other browser 5xx remain harness errors.
        ws.allow_http("GET", "/api/file", 502)
        file_errors = []
        page.on("response", lambda r: file_errors.append(r.url)
                if _request_for(r, "/api/file") and r.status == 502 else None)
        url = ws.url + f"/api/file?path={name}&as=pdf"
        page.route(url, lambda route: route.fulfill(status=502, content_type="text/plain; charset=utf-8", body=reason))
        with page.expect_response(url) as converted:
            _file(page, name).click()
        assert converted.value.status == 502
        expect(page.locator(_TITLE)).to_have_text(name)
        expect(page.locator(f"{_RENDERED} .pv-error")).to_have_text(reason)
        expect(page.locator(".pv-pages")).to_have_count(0)
        expect(page.locator('[data-role="preview-pages"]')).to_be_hidden()
        assert file_errors == [url]


def test_pvtabs_duplicate_paths_remote_close_and_local_clear(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("documents",)) as ws:
        for folder, heading in (("a", "First directory note"), ("b", "Second directory note")):
            (ws.docs / folder).mkdir()
            (ws.docs / folder / "note.md").write_text(f"# {heading}\n", encoding="utf-8")
        page = ws.open_page()
        for folder, heading in (("a", "First directory note"), ("b", "Second directory note")):
            _file(page, folder).click()
            _file(page, f"{folder}/note.md").click()
            expect(page.locator(f"{_RENDERED} h1")).to_have_text(heading)
            if folder == "a":
                page.locator('#files-pane .ws-file-row.up button[data-kind="dir"]').click()
        strip = page.locator("#pvstrip")
        expect(strip.locator(".ws-open-name")).to_have_text(["a/note.md", "b/note.md"])
        menu = page.locator("#pvstrip-menu")
        trigger = page.locator("#pvstrip-trigger")
        trigger.click()
        expect(menu).to_be_visible()
        for folder in ("a", "b"):
            select = menu.locator(f'[data-action="select-open-file"][title="{folder}/note.md"]')
            label, directory = select.locator(".ws-open-name"), select.locator(".ws-menu-sub:not(.pv-tag)")
            expect(label).to_have_text("note.md")
            expect(directory).to_have_text(folder)
            top, bottom = label.bounding_box(), directory.bounding_box()
            assert bottom["y"] >= top["y"] + top["height"] - 1, (top, bottom)
            assert bottom["x"] == pytest.approx(top["x"], abs=1)
        menu.locator('[data-action="select-open-file"][title="a/note.md"]').click()
        expect(page.locator(f"{_RENDERED} h1")).to_have_text("First directory note")

        other = ws.open_second_device()
        expect(other.locator("#pvstrip .ws-open-name")).to_have_text(["a/note.md", "b/note.md"])
        other.locator("#pvstrip-trigger").click()
        remote_menu = other.locator("#pvstrip-menu")
        remote_row = remote_menu.locator(".ws-open-row").filter(has=other.locator('[title="a/note.md"]'))
        with other.expect_response(lambda r: _request_for(r, "/api/preview/open") and r.request.method == "POST") as closed:
            remote_row.locator('[data-action="close-open-file"]').click()
        assert closed.value.status == 200 and closed.value.json()["ok"] is True
        active = strip.locator(".ws-open-row.is-active")
        expect(active.locator(".pv-tag")).to_have_text("另一端已关闭")
        expect(page.locator(f"{_RENDERED} h1")).to_have_text("First directory note")
        active.locator('[data-action="select-open-file"]').click()
        expect(active.locator(".pv-tag")).to_have_count(0)
        expect(page.locator(f"{_RENDERED} h1")).to_have_text("First directory note")
        active.locator('[data-action="close-open-file"]').click()
        expect(page.locator(_TITLE)).to_have_text("请选择文件")
        expect(page.locator(f"{_RENDERED} h1")).to_have_count(0)
        expect(strip.locator(".ws-open-name")).to_have_text(["note.md"])
        expect(strip.locator(".ws-open-row.is-active")).to_have_count(0)
