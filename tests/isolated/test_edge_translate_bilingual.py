"""Real Edge bilingual preview regressions; only the translation model is stubbed."""
from __future__ import annotations

from io import BytesIO
import json
import re
import threading
from urllib.parse import urlsplit

import pytest


_playwright = pytest.importorskip('playwright.sync_api')
expect = _playwright.expect
EdgeTimeout = _playwright.TimeoutError


BAR = '.tp-wrap .tp-bar-txt'
CZ = '这是用于检查双语显示以及文档阅读位置的一段中文译文。'


def make_pdf(pages: list[str]) -> bytes:
    """Place each fixture line in a distinct PDF text row, without a synthetic text layer."""
    import pymupdf

    with pymupdf.open() as pdf:
        for text in pages:
            page = pdf.new_page(width=612, height=792)
            assert len(text.splitlines()) <= 30, 'fixture text must fit on the page'
            # A single text stream carries PDF line breaks; separate BT/ET streams
            # leave pdf.js free to treat each row as an unmarked text run.
            page.insert_text((40, 64), text, fontsize=10, lineheight=2.4)
        return pdf.tobytes()


def numbered(blocks):
    return '\n'.join(f'@@{i}\n{block}' for i, block in enumerate(blocks, 1) if block is not None)


def translated(text):
    # Carry a single stable word across languages for hit-count and anchor tests.
    label = text.split()[0]
    return f'{label} {CZ}'


class TranslationStub:
    """In-process loopback Messages peer; preserve real browser API, stages, and cache writes."""

    def __init__(self, pages=None, reply=None, geometry=()):
        self.pages = pages or {}
        self.reply = reply if reply is not None else lambda blocks: numbered(map(translated, blocks))
        self.geometry = geometry
        self.calls = []
        self.errors = []
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.release.set()

    def __call__(self, handler):
        try:
            assert handler.command == 'POST' and handler.path == '/v1/messages'
            payload = json.loads(handler.rfile.read(int(handler.headers['Content-Length'])))
            content = payload['messages'][0]['content']
            if isinstance(content, list):
                image, prompt = content
                assert image['type'] == 'image' and len(image['source']['data']) > 100
                text = prompt['text']
                if text == 'Locate the figures on this page.':
                    call, answer = (3, text), json.dumps({'figures': self.geometry})
                elif text == 'Find the body rectangle.':
                    call, answer = ('furniture', text), '{}'
                else:
                    assert text.endswith('Transcribe this page.'), text
                    layer = text.split('TEXT LAYER:\n\n', 1)[-1].removesuffix('Transcribe this page.').strip()
                    lines = tuple(layer.splitlines())
                    blocks = self.pages.get(lines[0] if lines else '', lines)
                    assert blocks, 'missing transcription fixture for raster-only page'
                    call, answer = (1, layer), '@@B\n' + '\n@@B\n'.join(blocks)
            elif re.search(r'^@@1$', content, re.M):
                core = content.split('\n\n@@CTX-AFTER\n', 1)[0]
                blocks = tuple(s.strip() for s in re.split(r'^@@\d+$', core, flags=re.M)[1:])
                call, answer = (2, blocks), self.reply(blocks)
            else:
                call, answer = (0, content), translated(content)
            with self.lock:
                self.calls.append(call)
            assert self.release.wait(15), 'test did not release the held model response'
        except Exception as exc:
            with self.lock:
                self.errors.append(str(exc))
            handler.send_error(422, 'Invalid test Messages request')
            return
        body = json.dumps({'content': [{'type': 'text', 'text': answer}]}).encode()
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(body)))
        handler.end_headers()
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Transactional refresh may abort requests which belonged to the old source generation.
            pass

    def snapshot(self):
        with self.lock:
            assert not self.errors, self.errors
            return list(self.calls)


def _open(page, name, *, mobile=False):
    if mobile:
        page.locator('#tabs [data-pane="files"]').click()
    page.locator(f'#files-pane button[data-rel="{name}"]').click()
    expect(page.locator('[data-role="preview-title"]')).to_have_text(name)
    expect(page.locator('#pvtr')).to_be_enabled(timeout=12000)


def _done(page, n):
    expect(page.locator(BAR)).to_have_text(re.compile(rf'\b{n}/{n}\b'), timeout=15000)
    expect(page.locator('.tp-flow .tp-err')).to_have_count(0)


def _api_requests(page, path):
    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json)
            if req.method == 'POST' and urlsplit(req.url).path == path else None)
    return requests


def _cache_requests(page, src, n):
    """Wait for n complete PDF envelopes on disk, not just text painted on screen."""
    writes = {}

    def written(response):
        if response.ok and response.request.method == 'POST' and urlsplit(response.url).path == '/api/tr/cache':
            for entry in response.request.post_data_json.get('put', []):
                if entry['src'] == src and json.loads(entry['v'])['zh']:
                    writes[entry['k']] = entry['v']

    page.on('response', written)
    return writes, lambda: _wait_browser(page, lambda: len(writes) == n)


def _wait_browser(page, completed, *, timeout=12000):
    from time import monotonic

    deadline = monotonic() + timeout / 1000
    while not completed():
        assert monotonic() < deadline, 'browser never completed the expected network work'
        # Sync Playwright pumps its network callbacks while this browser-side timer runs.
        page.evaluate('() => new Promise(resolve => setTimeout(resolve, 25))')


def _get_cache(page, src, keys):
    origin = urlsplit(page.url)._replace(path='', query='', fragment='').geturl()
    response = page.request.post(origin + '/api/tr/cache', data={'get': list(keys), 'src': src},
                                 headers={'Origin': origin})
    assert response.ok, (response.status, response.text())
    return response.json()['hits']


def _local(page, keys):
    return page.evaluate('(keys) => Object.fromEntries(keys.map(k => [k, localStorage.getItem(k)]))', list(keys))


def _prose(label):
    return f'{label} describes the experimental controls and compares them with the independently observed measurements.'


def test_tr_onebutton_twostage_e2e_keeps_dom_and_hits_server_cache(edge_workspace):
    stub = TranslationStub()
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        name = 'paper.pdf'
        pages = [(_prose('Alpha'), _prose('Beta')), (_prose('Gamma'), _prose('Delta'))]
        (ws.docs / name).write_bytes(make_pdf(['\n'.join(lines) for lines in pages]))
        page = ws.open_page()
        calls = _api_requests(page, '/api/translate')
        writes, wait_writes = _cache_requests(page, name, 2)
        _open(page, name)
        button = page.locator('#pvtr')
        flow = page.locator('.tp-flow')
        expect(button).to_have_attribute('aria-pressed', 'false')
        expect(flow).to_be_hidden()
        assert calls == []
        stub.release.clear()
        try:
            button.click()
            expect(page.locator('.tp-wrap')).to_have_attribute('data-show', 'zh')
            expect(page.locator(BAR)).to_have_text(re.compile(r'\b0/2\b'))
        finally:
            stub.release.set()
        _done(page, 2)
        wait_writes()
        assert _get_cache(page, name, writes) == writes
        assert {key: json.loads(v)['z'] for key, v in _local(page, writes).items()} == writes
        assert [len([b for b in calls if b['stage'] == stage]) for stage in (1, 2)] == [2, 2]
        for lines in pages:
            s1 = next(i for i, body in enumerate(calls) if body.get('textlayer', '').splitlines() == list(lines))
            s2 = next(i for i, body in enumerate(calls) if body.get('blocks') == list(lines))
            assert s1 < s2 and len(calls[s1]['image']) > 100
        for block, en in zip(flow.locator('.tp-zh > .tp-blk').all(), sum(pages, ())):
            # The source counterpart is named .tp-src in the shipped renderer.
            expect(block.locator(':scope > p')).to_have_text(translated(en))
            expect(block.locator(':scope > .tp-src')).to_have_text(en)
        assert flow.locator('.tp-zh > .tp-blk').count() == 4
        page.evaluate('window.__painted = [...document.querySelectorAll(".tp-flow .tp-blk")]')
        first = calls.copy()
        for mode in ('src', 'zh'):
            button.click()
            expect(page.locator('.tp-wrap')).to_have_attribute('data-show', mode)
            if mode == 'src':
                expect(flow).to_be_hidden()
                expect(page.locator('.pdfpg').first).to_be_visible()
            else:
                expect(flow).to_be_visible()
            assert page.evaluate('window.__painted.every((el, i) => el === document.querySelectorAll(".tp-flow .tp-blk")[i])')
        assert calls == first
        assert len(stub.snapshot()) >= 4

        # A new profile cannot silently satisfy the reopen from this tab's localStorage.
        second = ws.open_second_device(path=None)
        responses = []
        second.on('response', lambda r: responses.append(r)
                  if urlsplit(r.url).path == '/api/tr/cache' and r.request.post_data_json.get('get') else None)
        second_calls = _api_requests(second, '/api/translate')
        second.goto(ws.url + '/', wait_until='domcontentloaded')
        _open(second, name)
        assert all(v is None for v in _local(second, writes).values())
        if second.locator('#pvtr').get_attribute('aria-pressed') == 'false':
            second.locator('#pvtr').click()
        _done(second, 2)
        hits = {k: v for response in responses for k, v in response.json()['hits'].items()}
        assert hits == writes
        assert second_calls == []
        assert not ws.blocked_urls


@pytest.mark.parametrize('mobile', [False, True], ids=['fine-pointer', 'coarse-touch'])
def test_blockretry_only_resends_missing_block(edge_workspace, mobile):
    lines = tuple(_prose(label) for label in ('Alpha', 'Missing', 'Omega'))
    dropped = []

    # The queue re-sends a missing block alone once on its own; drop it there too so the page still
    # shows a yellow block, then let the manual retry succeed.
    def reply(blocks):
        def one(b):
            if b == lines[1] and len(dropped) < 2:
                dropped.append(len(blocks))
                return None
            return translated(b)
        return numbered(one(b) for b in blocks)

    stub = TranslationStub(reply=reply)
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        (ws.docs / 'retry.pdf').write_bytes(make_pdf(['\n'.join(lines)]))
        page = ws.open_mobile_page() if mobile else ws.open_page()
        calls = _api_requests(page, '/api/translate')
        _open(page, 'retry.pdf', mobile=mobile)
        page.locator('#pvtr').click()
        fallback = page.locator('.tp-blk.tp-fallback')
        button = fallback.locator('.tp-blk-retry')
        whole_page = page.locator('.tp-page-retry2')
        expect(fallback).to_have_count(1, timeout=15000)
        expect(fallback).to_contain_text(lines[1])
        expect(whole_page).to_be_visible()
        assert page.evaluate("matchMedia('(pointer: coarse)').matches") is mobile
        if mobile:
            for retry in (button, whole_page):
                expect(retry).to_have_css('opacity', '1')
                rect = retry.bounding_box()
                assert rect['width'] >= 44 and rect['height'] >= 44, rect
            expect(page.locator('.tp-flow')).to_have_css('--tp-base', '15px')
        else:
            assert page.evaluate("matchMedia('(pointer: fine)').matches")
            page.mouse.move(4, 4)
            expect(button).to_have_css('opacity', '0')
            fallback.hover()
            assert float(button.evaluate('el => getComputedStyle(el).opacity')) > .9
        assert dropped == [3, 1], 'the missing block was re-sent alone once before giving up'
        untouched = page.locator('.tp-blk:not(.tp-fallback)').all_text_contents()
        before = calls.copy()
        button.tap() if mobile else button.click()
        expect(fallback).to_have_count(0)
        expect(whole_page).to_have_count(0)
        expect(page.locator('.tp-blk > p').nth(1)).to_have_text(translated(lines[1]))
        assert [page.locator('.tp-blk').nth(i).text_content() for i in (0, 2)] == untouched
        assert [(b['stage'], b['blocks']) for b in calls[len(before):]] == [(2, [lines[1]])]
        assert stub.snapshot()[-1] == (2, (lines[1],))
        assert not ws.blocked_urls


@pytest.mark.parametrize('reverse', [False, True], ids=['forward', 'reverse'])
def test_seamorder_seamchain_welds_in_source_order(edge_workspace, reverse):
    # Anchor each page independently, and vary the *real stage-2 response* order at the HTTP boundary.
    tail1 = 'The first sentence crosses a page boundary without stopping for a heading and begins'
    head2 = 'with the continuation of the first sentence where it demonstrates the expected optical results.'
    tail2 = 'The second sentence then continues over a different page boundary and demonstrates'
    head3 = 'the previous conclusion in another example, with measurements agreed by independent observers.'
    intro = _prose('Introduction')
    last = _prose('Conclusion')
    en = [(intro, tail1), (head2, tail2), (head3, last)]
    s1 = {intro: en[0], head2: ('[[PAGE-CONT]] ' + head2, tail2), head3: ('[[PAGE-CONT]] ' + head3, last)}
    authoritative1 = '甲段证明这项技术可以跨页保持完整的阅读次序，不会因为换页而遗漏尾句。'
    authoritative2 = '乙段表明下面的试验也可独立重复观察，读者仍会准确地看到最后的结论。'
    duplicates = ('错误的第一份独立续句。', '错误的第二份独立续句。')
    stages = [[CZ, authoritative1], [duplicates[0], authoritative2], [duplicates[1], '这是最后一段。']]
    order = (2, 1, 0) if reverse else (0, 1, 2)
    released = [threading.Event() for _ in en]
    arrived = [threading.Event() for _ in en]

    def reply(blocks):
        first = blocks[0].removeprefix('[[PAGE-CONT]] ')
        i = next(i for i, (key, _) in enumerate(en) if first.startswith(key))
        arrived[i].set()
        assert released[i].wait(15), f'page {i+1} gate was never released'
        return numbered(stages[i])

    stub = TranslationStub(s1, reply)
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        (ws.docs / 'seams.pdf').write_bytes(make_pdf(['\n'.join(lines) for lines in en]))
        page = ws.open_page()
        _open(page, 'seams.pdf')
        page.locator('#pvtr').click()
        try:
            _wait_browser(page, lambda: all(gate.is_set() for gate in arrived))
            for i in order:
                released[i].set()
                expect(page.locator('.tp-flow .tp-unit').nth(i).locator('.tp-blk')).to_have_count(2, timeout=10000)
        finally:
            for gate in released:
                gate.set()
        _done(page, 3)
        zh = page.locator('.tp-blk > p').all_text_contents()
        assert zh == [CZ, authoritative1, authoritative2, '这是最后一段。']
        expect(page.locator('.tp-weld[data-weld-src="2"]')).to_have_count(1)
        expect(page.locator('.tp-weld[data-weld-src="3"]')).to_have_count(1)
        assert all(bad not in ''.join(zh) for bad in duplicates)
        assert len([c for c in stub.snapshot() if c[0] == 2]) == 3
        assert not ws.blocked_urls


@pytest.mark.parametrize('mobile', [False, True], ids=['desktop', 'mobile'])
def test_listpair_references_and_typescale(edge_workspace, mobile):
    body_a, body_b = _prose('First'), _prose('AppendixBody')
    en_list = '- Lantern setup\n- Mirror spacing'
    zh_list = '- 安装灯架\n- 调整镜距'
    fig = '[[FIGURE]]\nFigure 1: Synthetic test chart.'
    cap = '[[FIGURE]]\n图 1：用于测试的示意图。'
    ref1 = '[1] A. Example. A sufficiently long citation printed unmodified in the digital source. 2024.'
    ref2 = '[2] B. Example. Another citation inherited across the boundary into the following page. 2025.'
    stub = TranslationStub(
        {body_a: (body_a, en_list, fig, '## References', ref1), ref2: (ref2, '## Appendix', body_b)},
        lambda blocks: numbered({body_a: CZ, en_list: zh_list, fig: cap, '## Appendix': '## 附录', body_b: CZ}[b]
                                for b in blocks),
    )
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        (ws.docs / 'style.pdf').write_bytes(make_pdf([
            '\n'.join([body_a, 'Lantern setup', 'Mirror spacing', 'Figure 1: Synthetic test chart.', 'References', ref1]),
            '\n'.join([ref2, 'Appendix', body_b]),
        ]))
        page = ws.open_mobile_page() if mobile else ws.open_page()
        _open(page, 'style.pdf', mobile=mobile)
        page.locator('#pvtr').click()
        _done(page, 2)
        items = page.locator('.tp-flow .tp-list > li')
        assert items.count() == 2
        for item, zh, en in zip(items.all(), ('安装灯架', '调整镜距'), ('Lantern setup', 'Mirror spacing')):
            expect(item.locator(':scope > p')).to_have_text(zh)
            expect(item.locator(':scope > .tp-src')).to_have_text(en)
        expect(page.locator('.tp-flow .tp-list ul')).to_have_count(0)
        for ref in (ref1, ref2):
            cite = page.locator('.tp-blk').filter(has_text=ref)
            expect(cite.locator(':scope > p')).to_have_text(ref)
            expect(cite.locator('.tp-src, button')).to_have_count(0)
        expect(page.locator('.tp-flow .tp-blk > h2')).to_have_text(['References', '附录'])
        assert {b for stage, blocks in stub.snapshot() if stage == 2 for b in blocks} == {
            body_a, en_list, fig, '## Appendix', body_b,
        }
        expect(page.locator('.tp-figcap')).to_contain_text('用于测试的示意图')
        sizes = page.locator('.tp-flow').evaluate('''flow => {
            const size = (selector) => parseFloat(getComputedStyle(flow.querySelector(selector)).fontSize);
            return [parseFloat(getComputedStyle(flow).getPropertyValue('--tp-base')),
                ...['.tp-blk > p', '.tp-blk > .tp-src', '.tp-figcap', '.tp-figcap ~ .tp-src',
                   '.tp-list li > p', '.tp-list li > .tp-src'].map(size)];
        }''')
        base, body_zh, body_en, caption_zh, caption_en, list_zh, list_en = sizes
        assert base == (15 if mobile else 16)
        assert body_en == body_zh == list_zh == list_en == base, sizes
        assert 0.88 * base <= caption_zh == caption_en < base, sizes
        assert not ws.blocked_urls


def _find_shortcut(page, modifier, *, consumed):
    # Observe defaultPrevented after the app's handlers, from a real key press.
    page.evaluate('''() => {
        window.__findKey = null;
        window.addEventListener('keydown', function recordFind(e) {
            if (e.key.toLowerCase() !== 'f') return;
            window.__findKey = [e.isTrusted, e.defaultPrevented];
            window.removeEventListener('keydown', recordFind);
        });
    }''')
    page.keyboard.press(f'{modifier}+f')
    assert page.evaluate('window.__findKey') == [True, consumed]


@pytest.mark.parametrize('mode, modifier', [('zh', 'Control'), ('both', 'Meta')])
def test_findbar_counts_painted_bilingual_and_unpainted_text_without_rewriting_blocks(edge_workspace, mode, modifier):
    stub = TranslationStub()
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        # Each of the first three pages contributes one source and one translated hit;
        # the last page is outside the queue window and contributes only extracted text.
        lines = [_prose(f'Page{i:02d}') for i in range(1, 9)]
        lines[0] = _prose('Beacon')
        lines[-1] = _prose('Beacon')
        (ws.docs / 'search.pdf').write_bytes(make_pdf([s + '\n' + _prose(f'Detail{i:02d}') for i, s in enumerate(lines)]))
        page = ws.open_page((1740, 900), path=None)
        if mode == 'both':
            page.add_init_script("if (window === top && location.protocol === 'http:') localStorage.setItem('ws:width:preview', '800')")
        page.goto(ws.url + '/', wait_until='domcontentloaded')
        calls = _api_requests(page, '/api/translate')
        _open(page, 'search.pdf')
        page.locator('#preview-pane').click(position={'x': 20, 'y': 100})
        _find_shortcut(page, modifier, consumed=False)
        expect(page.locator('#tpfindbar')).to_have_count(0)
        page.keyboard.press('Escape')
        page.locator('#pvtr').click()
        expect(page.locator('.tp-wrap')).to_have_attribute('data-show', mode)
        flow = page.locator('.tp-flow')
        expect(flow.locator('.tp-blk > p').first).to_contain_text(CZ, timeout=15000)
        # Stop the queue before navigation to the unpainted hit; both the extracted
        # text and the painted Range hits must be searchable without new DOM content.
        page.locator('.tp-bar-btn').click()
        unpainted = flow.locator('.tp-unit').last
        expect(unpainted.locator('.tp-blk')).to_have_count(0)
        painted = flow.locator('.tp-unit').first
        original_html = painted.evaluate('el => el.innerHTML')
        page.locator('#preview-pane').click(position={'x': 20, 'y': 100})
        _find_shortcut(page, modifier, consumed=True)
        search = page.locator('#tpfindbar input')
        expect(search).to_be_focused()
        search.fill('beacon')
        expect(page.locator('#tpfindn')).to_have_text('1/3')
        assert page.evaluate('''() => {
            const regions = ['tpfind', 'tpfind-cur'].flatMap(k => [...(CSS.highlights.get(k) || [])]);
            return regions.map(r => [r.toString(), !!r.startContainer.parentElement.closest('.tp-src')]).sort();
        }''') == [['Beacon', False], ['Beacon', True]]
        search.press('Enter')
        expect(page.locator('#tpfindn')).to_have_text('2/3')
        search.press('Enter')
        expect(page.locator('#tpfindn')).to_have_text('3/3')
        expect(unpainted).to_have_class(re.compile(r'\btp-find-current\b'))
        assert not any('Beacon' in b.get('textlayer', '') and 'Detail07' in b.get('textlayer', '') for b in calls)
        search.fill(CZ)
        expect(page.locator('#tpfindn')).to_have_text(re.compile(r'^1/[1-9]\d*$'))
        assert page.evaluate("[...CSS.highlights.get('tpfind-cur')][0].toString()") == CZ
        search.press('Escape')
        expect(page.locator('#tpfindbar')).to_have_count(0)
        assert page.evaluate("!CSS.highlights.has('tpfind') && !CSS.highlights.has('tpfind-cur')")
        expect(flow.locator('mark, .tp-find-current')).to_have_count(0)
        assert painted.evaluate('el => el.innerHTML') == original_html
        if mode == 'both':
            page.locator('#pvlay [data-v="src"]').click()
        else:
            page.locator('#pvtr').click()
        expect(page.locator('.tp-wrap')).to_have_attribute('data-show', 'src')
        _find_shortcut(page, modifier, consumed=False)
        expect(page.locator('#tpfindbar')).to_have_count(0)
        stub.snapshot()
        assert not ws.blocked_urls


def test_tr_fontsize_scales_both_languages_and_persists_across_browser_restart(edge_workspace):
    stub = TranslationStub()
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        name = 'font.pdf'
        (ws.docs / name).write_bytes(make_pdf([_prose('Alpha') + '\n' + _prose('Beta')]))
        page = ws.open_page()
        _open(page, name)
        page.locator('#pvtr').click()
        _done(page, 1)

        def sizes(tab):
            return tab.locator('.tp-flow').evaluate('''flow => {
                const block = flow.querySelector('.tp-blk');
                return [parseFloat(getComputedStyle(flow).getPropertyValue('--tp-base')),
                    ...[':scope > p', ':scope > .tp-src p'].map(s => parseFloat(getComputedStyle(block.querySelector(s)).fontSize))];
            }''')

        initial = sizes(page)
        assert initial == [16, 16, 16]
        header = page.locator('#preview-pane')
        minus = header.locator('[data-action="preview-zoom-out"]')
        plus = header.locator('[data-action="preview-zoom-in"]')
        expect(minus).to_have_text('−')
        expect(plus).to_have_text('＋')
        minus.click()
        smaller = sizes(page)
        assert smaller[0] < initial[0]
        assert [v / initial[i] for i, v in enumerate(smaller)] == pytest.approx([smaller[0] / initial[0]] * 3)
        for _ in range(3):
            plus.click()
        larger = sizes(page)
        assert larger[0] > initial[0]
        assert [v / initial[i] for i, v in enumerate(larger)] == pytest.approx([larger[0] / initial[0]] * 3)
        assert page.evaluate("Number(localStorage.getItem('tp:font-size'))") == larger[0]
        page = ws.restart_page()
        _open(page, name)
        if page.locator('#pvtr').get_attribute('aria-pressed') == 'false':
            page.locator('#pvtr').click()
        _done(page, 1)
        assert sizes(page) == larger
        stub.snapshot()
        assert not ws.blocked_urls


def test_tr_refresh_cancel_then_purge_both_cache_tiers_before_retranslation(edge_workspace):
    stub = TranslationStub()
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        name = 'refresh.pdf'
        (ws.docs / name).write_bytes(make_pdf(['\n'.join(_prose(f'{label}{i}') for i in (1, 2)) for label in ('Alpha', 'Beta')]))
        page = ws.open_page()
        translate = _api_requests(page, '/api/translate')
        cache = _api_requests(page, '/api/tr/cache')
        writes, wait_writes = _cache_requests(page, name, 2)
        _open(page, name)
        page.locator('#pvtr').click()
        _done(page, 2)
        wait_writes()
        before = _get_cache(page, name, writes)
        assert before == writes
        local = _local(page, before)
        assert all(local.values())
        fresh = page.locator('#pvfresh')
        ask = page.locator('.tp-wrap .tp-ask')
        fresh.click()
        expect(ask).to_be_visible()
        assert not any('purge' in b for b in cache)
        ask.locator('button.ghost').click()
        expect(ask).to_have_count(0)
        assert _local(page, before) == local
        assert _get_cache(page, name, before) == before
        assert len(translate) == 4
        stub.release.clear()
        try:
            fresh.click()
            expect(ask).to_be_visible()
            with page.expect_response(lambda r: urlsplit(r.url).path == '/api/tr/cache' and
                                      'purge' in r.request.post_data_json) as purging:
                ask.locator('button:not(.ghost)').click()
            response = purging.value
            assert response.ok and response.json()['deleted'] == 2
            purged = [b['purge'] for b in cache if 'purge' in b]
            assert len(purged) == 1 and purged[0]['src'] == name and set(purged[0]['keys']) == before.keys()
            assert _get_cache(page, name, before) == {}
            assert all(v is None for v in _local(page, before).values())
            expect(page.locator(BAR)).to_have_text('0/2')
        finally:
            stub.release.set()
        _done(page, 2)
        assert [len([b for b in translate if b['stage'] == s]) for s in (1, 2)] == [4, 4]
        stub.snapshot()
        assert not ws.blocked_urls


# Get the same real paragraph range before and after reload. Source <pre> is one text node;
# rendered Markdown and translated text have individual paragraph elements.
_ANCHOR = '''([selector, key, move]) => {
    const box = document.querySelector(selector);
    if (!box || !box.clientHeight) return null;
    let range;
    if (box.tagName === 'PRE') {
        const node = box.firstChild;
        const start = node.textContent.indexOf(key);
        if (start < 0) return null;
        range = new Range();
        range.setStart(node, start);
        range.setEnd(node, start + key.length);
    } else {
        range = [...box.querySelectorAll('.tp-unit')].find(e => e.querySelector('.tp-src')?.textContent.startsWith(key));
        if (!range) return null;
    }
    const pos = () => range.getBoundingClientRect().top - box.getBoundingClientRect().top - .35 * box.clientHeight;
    if (move) box.scrollTop += pos() + 5;
    const mid = box.getBoundingClientRect().top + .35 * box.clientHeight;
    const unit = [...box.querySelectorAll('.tp-unit')].find(e => {
        const r = e.getBoundingClientRect();
        return r.top <= mid && mid < r.bottom;
    });
    return {offset: pos(), top: box.scrollTop, reading: unit?.querySelector('.tp-src')?.textContent.slice(0, 48),
        offsetParent: range.offsetParent?.className, offsetTop: range.offsetTop, height: range.offsetHeight};
}'''


@pytest.mark.parametrize('suffix, mode', [('txt', 'src'), ('md', 'zh'), ('tex', 'zh')])
def test_trreload_preserves_mode_cache_and_content_anchor_after_25_insertions(edge_workspace, suffix, mode):
    stub = TranslationStub()
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        name = f'edited.{suffix}'
        anchor = _prose('AnchorTarget')
        old = [_prose(f'Before{i:02d}') for i in range(19)] + [anchor] + [_prose(f'After{i:02d}') for i in range(28)]
        insert = [_prose(f'Insertion{i:02d}') for i in range(25)]
        src = ws.docs / name

        def store(paragraphs):
            plain = '\n\n'.join(paragraphs)
            if suffix == 'tex':
                plain = '\\documentclass{article}\n\\begin{document}\n' + plain + '\n\\end{document}\n'
            src.write_text(plain, encoding='utf-8')

        store(old)
        page = ws.open_page()
        cache_calls = _api_requests(page, '/api/tr/cache')
        _open(page, name)
        page.locator('#pvtr').click()
        expect(page.locator('.tp-flow .tp-zh p').first).to_contain_text(CZ, timeout=15000)
        # Cache and paint the anchor's own unit before editing; an initial pending
        # placeholder is not the reading position being tested.
        target_zh = page.locator('.tp-unit').filter(has=page.locator('.tp-src').get_by_text(anchor, exact=True)).locator('.tp-zh')
        if mode == 'zh':
            page.evaluate(_ANCHOR, ['.tp-flow', 'AnchorTarget', True])
            expect(target_zh).to_contain_text(CZ, timeout=15000)
        if mode == 'src':
            page.locator('#pvtr').click()
            selector = '[data-role="preview-source"]'
        else:
            selector = '.tp-flow'
        expect(page.locator('.tp-wrap')).to_have_attribute('data-show', mode)
        params = [selector, 'AnchorTarget', True]
        expect(page.locator(selector)).to_be_visible()
        before = page.evaluate(_ANCHOR, params)
        assert before['top'] > 100 and abs(before['offset'] + 5) <= 1, before
        if mode == 'zh':
            assert before['reading'].startswith('AnchorTarget'), before
        local = page.evaluate('''async () => {
            const { CACHE_VERSION } = await import('/static/translate/cache.js');
            return Object.fromEntries(Object.entries(localStorage).filter(([k]) => k.startsWith(`tp:${CACHE_VERSION}:`)));
        }''')
        assert local
        server = _get_cache(page, name, local)
        assert server
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        store(insert + old)
        marker = len(cache_calls)
        reload_button = page.locator('[data-action="preview-reload"]')
        expect(reload_button).to_have_text('↺')
        reload_button.click()
        expect(page.locator('[data-role="preview-source"]' if mode == 'src' else '.tp-flow')).to_contain_text('Insertion00')
        expect(page.locator('.tp-wrap')).to_have_attribute('data-show', mode)
        params[2] = False
        try:
            if mode == 'zh':
                expect(target_zh).to_contain_text(CZ, timeout=15000)
            expect(page.get_by_text('已重新读取原文', exact=True)).to_be_visible()
            after = page.wait_for_function(f'''([args, target]) => {{
                const a = ({_ANCHOR})(args);
                const aligned = a && Math.abs(a.offset) <= 24 && (!target || a.reading?.startsWith(target));
                if (!aligned) {{ window.__anchorSince = 0; return null; }}
                const now = performance.now();
                window.__anchorSince ||= now;
                return now - window.__anchorSince >= 400 ? a : null;
            }}''', arg=[params, 'AnchorTarget' if mode == 'zh' else None], timeout=12000).json_value()
        except (EdgeTimeout, AssertionError) as exc:
            exc.add_note(f'reading-line position: {before!r} → {page.evaluate(_ANCHOR, params)!r}')
            raise
        assert after['top'] > before['top'] + 200, (before, after)
        assert not any('purge' in body for body in cache_calls[marker:])
        assert _local(page, local) == local
        assert _get_cache(page, name, server) == server
        stub.snapshot()
        assert not ws.blocked_urls


def _graphic_pdf(*, raster, color):
    import pymupdf

    with pymupdf.open() as art, pymupdf.open() as pdf:
        drawing = art.new_page(width=400, height=300)
        drawing.draw_rect(pymupdf.Rect(40, 60, 200, 240), color=color, fill=color)
        for i in range(12):
            y = 64 + 14 * i
            drawing.draw_rect(pymupdf.Rect(220, y, 380, y + 6), color=(.45,) * 3, fill=(.45,) * 3)
        page = pdf.new_page(width=400, height=300)
        if raster:
            page.insert_image(page.rect, pixmap=drawing.get_pixmap(dpi=144))
        else:
            page.show_pdf_page(page.rect, art, 0)
        return pdf.tobytes()


def test_slidetr_image_only_pages_crop_figures_and_do_not_share_cache_keys(edge_workspace):
    from PIL import Image

    caption = '[[FIGURE]]\nFigure 1: Synthetic chart beside unrelated text bars.'
    stub = TranslationStub({'': ('# Scan', _prose('Raster'), caption)},
                           lambda blocks: numbered('[[FIGURE]]\n图 1：合成图表。' if b == caption else translated(b)
                                                   for b in blocks),
                           geometry=[{'left': 100, 'top': 200, 'right': 500, 'bottom': 800}])
    with edge_workspace(enable=('documents',), stub=stub) as ws:
        names = ('scan-a.pdf', 'scan-b.pdf')
        for name, color in zip(names, ((.1, .3, .7), (.7, .2, .1))):
            (ws.docs / name).write_bytes(_graphic_pdf(raster=True, color=color))
        page = ws.open_page()
        requests = _api_requests(page, '/api/translate')
        a, wait_a = _cache_requests(page, names[0], 1)
        b, wait_b = _cache_requests(page, names[1], 1)
        color_samples = []
        for name, wait in zip(names, (wait_a, wait_b)):
            _open(page, name)
            expect(page.locator('#pvtr')).to_have_attribute('aria-pressed', 'false')
            def vector_request(request):
                return (request.method == 'POST' and urlsplit(request.url).path == '/api/figvec'
                        and request.post_data_json.get('path') == name)

            # Wait for the completed browser verdict, not the initial raster
            # painted before the vector request resolves.
            with page.expect_request(lambda req: vector_request(req) and req.post_data_json.get('reject', '')
                                     .startswith(('verdict ok ', 'verdict final-no ')), timeout=15000):
                with page.expect_response(lambda res: vector_request(res.request)
                                          and 'reject' not in res.request.post_data_json, timeout=15000) as vector:
                    page.locator('#pvtr').click()
            assert vector.value.status in (200, 204)
            _done(page, 1)
            holder = page.locator('.tp-blk > .tp-assetbox')
            art = holder.locator(':scope > :is(canvas, svg).tp-asset')
            expect(art).to_be_visible(timeout=15000)
            expect(page.locator('.tp-blk > .tp-assetbox + .tp-figcap')).to_contain_text('合成图表')
            expect(page.locator('.tp-assetbox:has(> :is(canvas, svg).tp-asset)')).to_have_count(1)
            with Image.open(BytesIO(holder.screenshot())) as png:
                ratio = png.width / png.height
                assert ratio == pytest.approx(160 / 180, abs=.09), ratio
                r, g, blue = png.convert('RGB').getpixel((png.width // 2, png.height // 2))
                figure = art.evaluate('el => ({tag: el.localName, images: el.querySelectorAll("image").length})')
                sent_image = vector.value.status == 200 and '<image' in vector.value.text()
                color_samples.append((name, r, g, blue, vector.value.status, sent_image, figure))
            wait()
        # Revisit A with its previous cache envelope, without another model call.
        previous = list(requests)
        _open(page, names[0])
        if page.locator('#pvtr').get_attribute('aria-pressed') == 'false':
            page.locator('#pvtr').click()
        _done(page, 1)
        assert [body for body in requests[len(previous):] if body['stage'] != 3] == []
        shots = [body for body in requests if body['stage'] == 1]
        assert len(shots) == 2 and all(not body['textlayer'] for body in shots)
        assert shots[0]['image'] != shots[1]['image']
        assert a.keys().isdisjoint(b)
        assert sum(body['stage'] == 3 for body in previous) == 2
        stub.snapshot()
        for name, r, g, blue, status, sent_image, figure in color_samples:
            dominant, others = (blue, (r, g)) if name == names[0] else (r, (blue, g))
            assert dominant > max(others), (name, status, sent_image, figure, (r, g, blue))
        assert not ws.blocked_urls


def test_vecstate_zero_layout_retries_then_reuses_the_same_vector(edge_workspace):
    # The browser uses the shipped figure controller and the real /api/figvec.
    # Drive its DOM boundary directly to make the zero-width and raster replacement
    # timings deterministic, instead of relying on a resize to race its fetch.
    with edge_workspace(enable=('documents',)) as ws:
        name = 'vector.pdf'
        (ws.docs / name).write_bytes(_graphic_pdf(raster=False, color=(.1, .3, .7)))
        (ws.docs / 'blank-crop.pdf').write_bytes(make_pdf(['The only text is well above the tested rectangle.']))
        page = ws.open_page()
        requests = _api_requests(page, '/api/figvec')
        result = page.evaluate('''async () => {
            const { createFigureController } = await import('/static/translate/figures.js');
            const state = { srcKind: 'pdf', rel: 'vector.pdf' };
            const controller = createFigureController({document, getState: () => state, IntersectionObserver: null});
            const { tryVector } = controller._internal;
            const holder = document.createElement('div');
            const raster = document.createElement('canvas');
            holder.style.width = '320px';
            holder.hidden = true;
            holder.append(raster);
            document.body.append(holder);
            const crop = {left: 9, top: 19, width: 42, height: 62};
            const unit = {page: 1, exact: true};
            try {
                const hidden = await tryVector(unit, holder, crop);
                const untouched = holder.firstChild === raster && Object.keys(unit).length === 2;
                holder.hidden = false;
                const visible = await tryVector(unit, holder, crop);
                const first = holder.querySelector('svg')?.outerHTML;
                holder.replaceChildren(raster);
                const cached = await tryVector(unit, holder, crop);
                const identical = !!first && first === holder.querySelector('svg')?.outerHTML;
                const SVG = !!unit.vecSvg && unit.vector === true;
                state.rel = 'blank-crop.pdf';
                holder.replaceChildren(raster);
                const empty = await tryVector({page: 1, exact: true}, holder, crop);
                return {hidden, untouched, visible, cached, identical, SVG, empty, raster: holder.firstChild === raster};
            } finally {
                controller.reset();
                holder.remove();
            }
        }''')
        assert result == {'hidden': 'retry', 'untouched': True, 'visible': 'ok', 'cached': 'ok',
                          'identical': True, 'SVG': True, 'empty': 'final-no', 'raster': True}
        assert [body['path'] for body in requests if 'reject' not in body] == [name, 'blank-crop.pdf']
        assert not ws.blocked_urls
