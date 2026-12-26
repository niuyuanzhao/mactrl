"""Real Edge reading, SSE and detached windows against private Workspace listeners.

Read progress is checked both at its CAS endpoint and at its on-screen anchor.
The EventSource tap records native deliveries; it does not supply events. Only
translation model replies and the editor's upstream HTML are test doubles.
"""
from __future__ import annotations

import json
import re
import textwrap
import time
from urllib.parse import parse_qs, urlsplit

import pytest


_TITLE = '[data-role="preview-title"]'
_RENDERED = '[data-role="preview-rendered"]'
_SOURCE = '[data-role="preview-source"]'
_FLOW = '.tp-flow'
_FOLLOW = '[data-action="preview-follow"]'
_HOLD = '[data-role="reading-hold"]'
_TERM = '#terminal-main-viewport .xterm-screen'
_READ = '/api/read'
_PDF = 'reading.pdf'
_ANSI = 'ReadPosition'


_WATCH_TAP = r"""(() => {
    if (window.__readWire) return;
    const wire = window.__readWire = {streams: [], messages: [], scrolls: []};
    window.EventSource = new Proxy(window.EventSource, {construct(target, args, ctor) {
        const source = Reflect.construct(target, args, ctor);
        if (new URL(source.url).pathname === '/api/read/watch') {
            wire.streams.push(source);
            source.addEventListener('message', event => {
                wire.messages.push({id: event.lastEventId, data: JSON.parse(event.data)});
            });
        }
        return source;
    }});
    document.addEventListener('scroll', event => {
        const el = event.target;
        if (el instanceof Element && el.matches('.tp-flow,.ws-preview-source,.ws-preview-rendered')) {
            wire.scrolls.push({top: el.scrollTop, at: performance.now()});
        }
    }, true);
})();"""

# Locate the element (or character) on the *real* reader's 35% anchor line.
_OFFSET = r"""(box, [selector, marker]) => {
    let hit;
    if (selector === 'text') {
        const node = box.firstChild;
        const i = node?.nodeValue?.indexOf(marker) ?? -1;
        if (i < 0) return null;
        hit = document.createRange();
        hit.setStart(node, i);
        hit.setEnd(node, i + 1);
    } else {
        hit = [...box.querySelectorAll(selector)].find(node => node.textContent.trimStart().startsWith(marker));
    }
    if (!hit) return null;
    return hit.getClientRects()[0].top - box.getBoundingClientRect().top - box.clientHeight * 0.35;
}"""


def _until(page, check, what, *, timeout=12):
    deadline = time.monotonic() + timeout
    while not (result := check()):
        assert time.monotonic() < deadline, f'timed out waiting for {what}'
        page.wait_for_timeout(50)
    return result


def _active(page, name=None):
    if name:
        page.locator(_TITLE).filter(has_text=re.compile(rf'^{re.escape(name)}$')).wait_for(timeout=12_000)
    page.locator(_HOLD).wait_for(state='hidden', timeout=15_000)


def _open(ws, factory='open_page', *, path='/', viewport=(1440, 900)):
    page = getattr(ws, factory)(viewport=viewport, path=None)
    page.add_init_script(_WATCH_TAP)
    page.goto(ws.url + path, wait_until='domcontentloaded')
    page.wait_for_function('window.__readWire.streams.some(s => s.readyState === EventSource.OPEN)', timeout=12_000)
    return page


def _file(page, rel):
    page.locator(f'#files-pane button[data-rel="{rel}"]').click()
    _active(page, rel.rsplit('/', 1)[-1])


def _post(page, body):
    status, result = page.evaluate(r"""async body => {
        const response = await fetch('/api/read', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        return [response.status, await response.json()];
    }""", body)
    assert status == 200, (status, result)
    return result


def _peek(page, rel):
    return _post(page, {'peek': {'rel': rel}})


def _response(response, action):
    request = response.request
    return (urlsplit(response.url).path == _READ and request.method == 'POST'
            and action in (request.post_data_json or {}))


def _wire(page, rel):
    return page.evaluate('rel => __readWire.messages.filter(m => m.data?.rel === rel && m.data?.pos)', rel)


def _watch_revision(page, rel, revision):
    events = _until(page, lambda: [m for m in _wire(page, rel) if m['data']['t'] == revision],
                    f'native SSE message for {rel} revision {revision}')
    assert len(events) == 1 and int(events[0]['id']) > 0, events


def _wheel(page, box, delta):
    rect = box.bounding_box()
    assert rect and rect['height'] > 0 and abs(delta) >= 1, (rect, delta)
    page.mouse.move(rect['x'] + rect['width'] / 2, rect['y'] + rect['height'] / 2)
    page.mouse.wheel(0, round(delta))


def _scroll(page, box, selector, marker, *, inside=0):
    # Translation renders lazily; painting intervening units may move a destination
    # after the first wheel. Re-measure and drive the remaining distance as a reader.
    deadline = time.monotonic() + 8
    while True:
        offset = box.evaluate(_OFFSET, [selector, marker])
        if offset is not None:
            delta = offset + inside
            if abs(delta) <= 2:
                return
            _wheel(page, box, delta)
        assert time.monotonic() < deadline, f'cannot reach {marker}: offset {offset!r}px'
        page.wait_for_timeout(110)


def _aligned(page, box, selector, marker, *, tolerance=25, timeout=12):
    # Report the actual geometry on failure, not just an absent progress badge.
    actual = None

    def aligned():
        nonlocal actual
        actual = box.evaluate(_OFFSET, [selector, marker])
        return actual is not None and abs(actual) <= tolerance

    try:
        _until(page, aligned, f'{marker} within {tolerance}px of reader anchor', timeout=timeout)
    except AssertionError as exc:
        exc.add_note(f'{marker}: anchor error = {actual!r}px')
        raise


def _pdf_page(box):
    return box.evaluate(r"""box => {
        const y = box.getBoundingClientRect().top + box.clientHeight * .35;
        const shell = [...box.querySelectorAll('.pdfpg')].find(el => {
            const r = el.getBoundingClientRect();
            return r.top <= y && y < r.bottom;
        });
        if (!shell) return null;
        const r = shell.getBoundingClientRect();
        return {page: Number(shell.dataset.n), rel: (y-r.top)/r.height};
    }""")


def _pdf_scroll(page, n, ratio=0.5):
    box = page.locator(_RENDERED)
    shell = box.locator(f'.pdfpg[data-n="{n}"]')
    shell.wait_for(state='visible', timeout=12_000)

    def positioned():
        offset = shell.evaluate(r"""(el, ratio) => {
            const box = el.closest('.ws-preview-rendered');
            const r = el.getBoundingClientRect();
            return r.top + r.height * ratio - box.getBoundingClientRect().top - box.clientHeight * .35;
        }""", ratio)
        if abs(offset) <= 2:
            return True
        _wheel(page, box, offset)
        return False

    # Blink can report a wheel in flight before the compositor has applied it.
    # Let each real input land before sending a corrective event.
    deadline = time.monotonic() + 8
    stable = 0
    while stable < 2:
        stable = stable + 1 if positioned() else 0
        assert time.monotonic() < deadline, f'local wheel never settled at PDF page {n}, fraction {ratio}'
        page.wait_for_timeout(130)
    _pdf_at(page, n, ratio, tolerance=.025)


def _pdf_at(page, n, ratio, *, tolerance=.05):
    def right_position():
        at = _pdf_page(page.locator(_RENDERED))
        return at and at['page'] == n and abs(at['rel'] - ratio) <= tolerance

    try:
        _until(page, right_position, f'PDF page {n} at fraction {ratio} ± {tolerance}')
    except AssertionError as exc:
        exc.add_note(f'actual PDF anchor = {_pdf_page(page.locator(_RENDERED))!r}')
        raise


def _saved(page, rel, action, *, view, after=0):
    with page.expect_response(lambda response: _response(response, 'save'), timeout=12_000) as observed:
        action()
    result = observed.value.json()
    assert observed.value.ok and not result.get('stale') and not result.get('version_mismatch'), result
    stored = _peek(page, rel)
    assert stored['t'] == result['t'] > after, stored
    assert stored['pos']['view'] == view and stored['pos']['at'], stored
    return stored


def _paper(ws, name=_PDF, page_count=9):
    # PyMuPDF supplies a real PDF and a non-scanned, 26-line text layer per page.
    import pymupdf

    with pymupdf.open() as doc:
        for n in range(1, page_count + 1):
            page = doc.new_page(width=520, height=700)
            rows = '\n'.join(f'PaperPage{n:02d} line {i:02d}. Distinct words for the test reader.' for i in range(26))
            page.insert_text((35, 56), rows, fontsize=11, lineheight=2.08)
        doc.save(ws.docs / name)


def _notes(ws, suffix):
    name = f'notes.{suffix}'
    # The identifier is near the start of a unique paragraph; no identical sigs.
    text = '\n\n'.join(f'{_ANSI}{i:03d} Durable notes describe a particular reading position.' for i in range(90))
    (ws.docs / name).write_text(text, encoding='utf-8')
    return name


def _stub_json(handler, result):
    payload = json.dumps(result).encode()
    handler.send_response(200)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def _translation(handler):
    if handler.command != 'POST' or handler.path != '/v1/messages':
        handler.send_error(404)
        return
    content = json.loads(handler.rfile.read(int(handler.headers['Content-Length'])))['messages'][0]['content']
    if isinstance(content, list):
        prompt = '\n'.join(block['text'] for block in content if block['type'] == 'text')
        if 'TEXT LAYER:' in prompt:
            layer = prompt.split('TEXT LAYER:', 1)[1].rsplit('Transcribe this page.', 1)[0]
            page = re.search(r'PaperPage\d+', layer)
            if page:
                reply = '\n\n'.join(f'@@B\n{row}' for row in layer.strip().splitlines() if row.strip())
            else:
                reply = _alignment_transcript(layer)
        else:
            reply = '{"figures": []}'
    elif re.search(r'^@@\d+$', content, flags=re.M):
        numbered = re.split(r'^@@(\d+)\n', re.split(r'^@@CTX-AFTER\s*$', content, flags=re.M)[0], flags=re.M)
        reply = '\n'.join(f'@@{index}\n{_block_translation(block.strip())}'
                          for index, block in zip(numbered[1::2], numbered[2::2]))
    else:
        reply = f'译文记录 {content}'
    _stub_json(handler, {'content': [{'type': 'text', 'text': reply}]})


def _translate(page, mode='zh'):
    page.locator('#pvtr').click(timeout=12_000)
    _mode(page, mode)
    rendered = page.locator(f'{_FLOW} .tp-zh').filter(has_text='译文记录').first
    try:
        rendered.wait_for(state='visible', timeout=12_000)
    except Exception as exc:
        exc.add_note(f'Translation DOM: {page.locator(_FLOW).inner_text()[:1200]!r}')
        raise


def _mode(page, mode):
    page.locator(f'.tp-wrap[data-show="{mode}"] {_FLOW}').wait_for(state='visible', timeout=15_000)
    if page.locator('#pvlay').is_visible():
        assert page.locator(f'#pvlay [data-v="{mode}"]').get_attribute('aria-pressed') == 'true'


def _no_traffic_outside(ws):
    assert ws.blocked_urls == [], ws.blocked_urls


@pytest.mark.parametrize('kind', ['pdf', 'md', 'txt'])
def test_edge_readsync_across_independent_devices(edge_workspace, kind):
    with edge_workspace(enable=('documents',), stub=_translation) as ws:
        if kind == 'pdf':
            _paper(ws)
            rel = _PDF
            copy = 'duplicate.pdf'
            (ws.docs / copy).write_bytes((ws.docs / rel).read_bytes())
        else:
            rel = copy = _notes(ws, kind)
        first = _open(ws)
        second = _open(ws, 'open_second_device')
        first.evaluate("localStorage.setItem('readsync.profile-test', 'first')")
        assert first.context != second.context
        assert second.evaluate("localStorage.getItem('readsync.profile-test')") is None
        _file(first, rel)
        _file(second, copy)
        # Markdown render and source use different layout and anchor codecs.
        if kind == 'md':
            second.locator('[data-preview-mode="source"]').click()
        src_box = first.locator(_SOURCE if kind == 'txt' else _RENDERED)
        dst_box = second.locator(_RENDERED if kind == 'pdf' else _SOURCE)
        src_box.wait_for(state='visible')
        dst_box.wait_for(state='visible')
        if kind == 'pdf':
            stored = _saved(first, rel, lambda: _pdf_scroll(first, 4), view='pdf')
            _watch_revision(second, rel, stored['t'])
            _pdf_at(second, 4, .5)
        else:
            marker = f'{_ANSI}041'
            stored = _saved(first, rel, lambda: _scroll(first, src_box, 'p' if kind == 'md' else 'text', marker),
                            view='md' if kind == 'md' else 'text')
            _watch_revision(second, rel, stored['t'])
            assert marker in stored['pos']['at']['sig'], stored
            _aligned(second, dst_box, 'text', marker)
        assert _peek(second, copy)['t'] == stored['t'], 'following should not echo a save'
        assert second.locator(_FLOW).is_hidden()
        _no_traffic_outside(ws)


def test_edge_readsync_follow_off_and_coalesced_sse(edge_workspace):
    with edge_workspace(enable=('documents',)) as ws:
        _paper(ws)
        first, second = _open(ws), _open(ws, 'open_second_device')
        for page in (first, second):
            _file(page, _PDF)
        initial = _saved(first, _PDF, lambda: _pdf_scroll(first, 3), view='pdf')
        _watch_revision(second, _PDF, initial['t'])
        _pdf_at(second, 3, .5)

        second.locator(_FOLLOW).click()
        assert second.locator(_FOLLOW).get_attribute('aria-pressed') == 'false'
        moved = _saved(first, _PDF, lambda: _pdf_scroll(first, 5), view='pdf', after=initial['t'])
        _watch_revision(second, _PDF, moved['t'])
        second.wait_for_timeout(1200)  # More than one follow apply interval.
        _pdf_at(second, 3, .5)
        second.locator(_FOLLOW).click()
        assert second.locator(_FOLLOW).get_attribute('aria-pressed') == 'true'
        _pdf_at(second, 5, .5)

        # Eight actual successful writes with distinct anchors. Drive the CAS wire
        # to beat the sender's scroll debounce and test the *receiver's* coalescing.
        begin = second.evaluate('__readWire.scrolls.length')
        burst = first.evaluate(r"""async ({rel, base, doc, ver, pos}) => {
            const stamped = [];
            for (let i = 0; i < 8; i++) {
                const at = {page: i % 2 ? 7 : 6, rel: .28 + .065 * i};
                const res = await fetch('/api/read', {method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({save: {rel, doc, ver, base, pos: {...pos, at}}})});
                const result = await res.json();
                stamped.push({status: res.status, result, at});
                base = result.t;
                await new Promise(r => setTimeout(r, 105));
            }
            return stamped;
        }""", {'rel': _PDF, 'base': moved['t'], 'doc': moved['doc'], 'ver': moved['ver'], 'pos': moved['pos']})
        assert all(item['status'] == 200 and not item['result'].get('stale') for item in burst), burst
        revisions = [item['result']['t'] for item in burst]
        assert revisions == sorted(set(revisions)) and revisions[0] > moved['t'], revisions
        for revision in revisions:
            _watch_revision(second, _PDF, revision)
        end = burst[-1]['at']
        _pdf_at(second, end['page'], end['rel'])
        second.wait_for_timeout(1200)  # Include the trailing placement and detect delayed echo.
        applied = second.evaluate('start => __readWire.scrolls.slice(start)', begin)
        assert 1 <= len(applied) <= 4, applied
        assert _peek(second, _PDF)['t'] == revisions[-1]
        _no_traffic_outside(ws)


@pytest.mark.parametrize('kind', ['pdf', 'md', 'txt'])
def test_edge_readsync_source_and_translation_without_switching_views(edge_workspace, kind):
    with edge_workspace(enable=('documents',), stub=_translation) as ws:
        if kind == 'pdf':
            _paper(ws)
            rel = _PDF
        else:
            rel = _notes(ws, kind)
        first, second = _open(ws), _open(ws, 'open_second_device')
        _file(first, rel)
        _file(second, rel)
        _translate(second)
        reader, translated = first.locator(_SOURCE if kind == 'txt' else _RENDERED), second.locator(_FLOW)
        if kind == 'pdf':
            stored = _saved(first, rel, lambda: _pdf_scroll(first, 4, .42), view='pdf')
            _watch_revision(second, rel, stored['t'])
            _tp_at(second, 4, .42)
            sent = _saved(second, rel, lambda: _tp_scroll(second, 6, .55), view='tp', after=stored['t'])
            assert sent['pos']['at']['page'] == 6, sent
            _watch_revision(first, rel, sent['t'])
            _pdf_at(first, 6, sent['pos']['at']['prel'], tolerance=.15)
        else:
            source_selector = 'p' if kind == 'md' else 'text'
            marker = f'{_ANSI}035'
            stored = _saved(first, rel, lambda: _scroll(first, reader, source_selector, marker),
                            view='md' if kind == 'md' else 'text')
            assert marker in stored['pos']['at']['sig'], stored
            _watch_revision(second, rel, stored['t'])
            # The reading unit includes its visible source *and* translation; the
            # translated child starts lower than the anchor for the whole unit.
            _aligned(second, translated, '.tp-unit', marker)
            marker = f'{_ANSI}057'
            def read_translation():
                # First get close enough to load the real translation; otherwise
                # painting intervening units can move this paragraph during debounce.
                _scroll(second, translated, '.tp-unit', marker, inside=36)
                translated.locator('.tp-zh').filter(has_text=f'译文记录 {marker}').wait_for(state='visible')
                _scroll(second, translated, '.tp-unit', marker, inside=36)
            sent = _saved(second, rel, read_translation, view='tp', after=stored['t'])
            assert marker in sent['pos']['at']['sig'], sent
            _watch_revision(first, rel, sent['t'])
            _aligned(first, reader, source_selector, marker)
        assert reader.is_visible() and first.locator(_FLOW).is_hidden()
        assert _peek(first, rel)['t'] == sent['t']
        _mode(second, 'zh')
        _no_traffic_outside(ws)


def _tp_page(page, n):
    return page.locator(f'{_FLOW} > .tp-unit').nth(n - 1)


def _tp_offset(page, n, rel):
    return _tp_page(page, n).evaluate(r"""(el, rel) => {
        const box = el.closest('.tp-flow'), r = el.getBoundingClientRect();
        return r.top + r.height * rel - box.getBoundingClientRect().top - box.clientHeight * .35;
    }""", rel)


def _tp_scroll(page, n, rel):
    # The model is loopback, but rendering is lazy. Bring the target into the
    # window, then confirm it has painted before measuring the final gesture.
    box = page.locator(_FLOW)
    deadline = time.monotonic() + 8
    stable = 0
    while stable < 3:
        unit = _tp_page(page, n)
        delta = _tp_offset(page, n, rel)
        settled = abs(delta) <= unit.bounding_box()['height'] * .02
        painted = unit.locator('.tp-zh').filter(has_text=f'译文记录 PaperPage{n:02d}').count()
        stable = stable + 1 if settled and painted else 0
        if not settled:
            _wheel(page, box, delta)
        assert time.monotonic() < deadline, f'local wheel never settled at translation page {n}, fraction {rel}'
        page.wait_for_timeout(140)


def _tp_at(page, n, rel):
    _until(page, lambda: abs(_tp_offset(page, n, rel)) < _tp_page(page, n).bounding_box()['height'] * .15,
           f'translation page {n} at in-page fraction {rel} ± 0.15')


@pytest.mark.parametrize('kind', ['pdf', 'txt'])
def test_edge_readprog_hidden_restore_cannot_overwrite_valid_progress(edge_workspace, kind):
    with edge_workspace(enable=('documents',)) as ws:
        if kind == 'pdf':
            _paper(ws)
            rel = _PDF
        else:
            rel = _notes(ws, kind)
        first = _open(ws)
        _file(first, rel)
        marker = f'{_ANSI}045'
        if kind == 'pdf':
            saved = _saved(first, rel, lambda: _pdf_scroll(first, 5), view='pdf')
        else:
            saved = _saved(first, rel, lambda: _scroll(first, first.locator(_SOURCE), 'text', marker), view='text')
        phone = ws.open_mobile_page(path=None)
        writes = []
        phone.on('request', lambda r: writes.append(r.post_data_json['save'])
                 if urlsplit(r.url).path == _READ and r.method == 'POST' and 'save' in (r.post_data_json or {}) else None)
        # A device with no local choice boots in the terminal tab and reopens the
        # shared last document. Its preview is loaded but has zero layout height.
        with phone.expect_response(lambda r: _response(r, 'open'), timeout=15_000) as opened:
            phone.goto(ws.url, wait_until='domcontentloaded')
        assert opened.value.json()['t'] == saved['t']
        phone.locator(_TITLE).filter(has_text=rel).wait_for(state='attached')
        assert phone.locator('#ws-main').get_attribute('data-pane') == 'term'
        assert phone.locator('#pvbody').evaluate('el => el.clientHeight') == 0
        # Exercise real reload/pagehide while deferred; neither may persist null/first-page progress.
        with phone.expect_response(lambda r: _response(r, 'open'), timeout=15_000) as reopened:
            phone.reload(wait_until='domcontentloaded')
        assert reopened.value.json()['pos'] == saved['pos']
        if kind == 'pdf':
            _until(phone, lambda: phone.locator(f'{_RENDERED} .pdfpage').count() == 9,
                   'all PDF page shells built while the preview is hidden')
        assert phone.locator('#pvbody').evaluate('el => el.clientHeight') == 0
        assert _peek(phone, rel)['t'] == saved['t'] and writes == []
        phone.locator('#tabs [data-pane="preview"]').tap()
        _active(phone, rel)
        if kind == 'pdf':
            try:
                _pdf_at(phone, 5, .5)
            except AssertionError as exc:
                exc.add_note(f'Persisted progress after reveal: {_peek(phone, rel)!r}; phone writes: {writes!r}')
                raise
        else:
            _aligned(phone, phone.locator(_SOURCE), 'text', marker)
        assert _peek(phone, rel)['t'] == saved['t'] and writes == []
        # Positive control: after the true restore, the save gate opens to local reading.
        if kind == 'pdf':
            newer = _saved(phone, rel, lambda: _pdf_scroll(phone, 6), view='pdf', after=saved['t'])
            assert newer['pos']['at']['page'] == 6
        else:
            marker = f'{_ANSI}055'
            newer = _saved(phone, rel, lambda: _scroll(phone, phone.locator(_SOURCE), 'text', marker),
                           view='text', after=saved['t'])
            assert marker in newer['pos']['at']['sig']
        assert len(writes) == 1
        _no_traffic_outside(ws)


@pytest.mark.parametrize('mode', ['src', 'zh'])
def test_edge_readprog_restores_translation_on_and_mode(edge_workspace, mode):
    with edge_workspace(enable=('documents',), stub=_translation) as ws:
        _paper(ws)
        first = _open(ws)
        _file(first, _PDF)
        _translate(first)
        if mode == 'src':
            # Widen to expose the layout switch, select original, then read the PDF.
            _widen_preview(first, 830)
            first.locator('#pvlay [data-v="src"]').click()
            first.locator(_FLOW).wait_for(state='hidden')
            stored = _saved(first, _PDF, lambda: _pdf_scroll(first, 4), view='pdf')
        else:
            stored = _saved(first, _PDF, lambda: _tp_scroll(first, 4, .55), view='tp')
        assert stored['pos']['at']['page'] == 4, stored
        assert stored['pos']['tp']['on'] is True and stored['pos']['tp']['mode'] == mode, stored
        second = _open(ws, 'open_second_device')  # auto-open the most recent document; no local preference
        _active(second, _PDF)
        if mode == 'src':
            _pdf_at(second, 4, .5)
            assert second.locator(_FLOW).is_hidden()
            # Prove translation was kept ON, not just a plain PDF in the same place.
            _widen_preview(second, 830)
            assert second.locator('#pvlay [data-v="src"]').get_attribute('aria-pressed') == 'true'
        else:
            _mode(second, 'zh')
            try:
                _tp_at(second, 4, stored['pos']['at']['prel'])
            except AssertionError as exc:
                exc.add_note(f'Saved anchor: {stored["pos"]!r}; actual offset: {_tp_offset(second, 4, .55)}px')
                raise
        assert _peek(second, _PDF)['t'] == stored['t'], 'restore itself wrote progress'
        _no_traffic_outside(ws)


def _drag(page, handle, dx):
    box = page.locator(handle).bounding_box()
    assert box, handle
    x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    try:
        page.mouse.move(x + dx, y, steps=8)
    finally:
        page.mouse.up()


def _widen_preview(page, width):
    before = page.locator('#preview-pane').bounding_box()['width']
    _drag(page, '#gutter-preview', before - width)
    _until(page, lambda: abs(page.locator('#preview-pane').bounding_box()['width'] - width) <= 2,
           f'preview gutter width {width}')



def _main_socket(page):
    page.locator(_TERM).wait_for(state='visible', timeout=12_000)
    page.wait_for_function("__edgeSockets.some(s => new URL(s.url).pathname === '/ws' && s.readyState === 1)")
    page.evaluate("window.__originalTerminalSocket = __edgeSockets.find(s => new URL(s.url).pathname === '/ws')")


def _lease_free(main, child):
    assert child.locator('#terminal-main-viewport .xterm').count() == 0
    assert child.evaluate("__edgeSockets.every(s => !['/ws', '/ws/sys'].includes(new URL(s.url).pathname))")
    assert main.evaluate('window.__originalTerminalSocket.readyState === WebSocket.OPEN')


def _popup(page, action, query, viewport=(1520, 900)):
    with page.expect_popup() as opened:
        action()
    child = opened.value
    child.wait_for_url(lambda url: all(parse_qs(urlsplit(url).query).get(k) == [v] for k, v in query.items()),
                       wait_until='domcontentloaded', timeout=12_000)
    child.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    return child


def _preferences(page):
    return page.evaluate("['filesoff', 'pvoff'].map(key => localStorage.getItem(key))")


def test_edge_popout_p3_collapse_and_pull_back_after_main_reload(edge_workspace):
    with edge_workspace(enable=('documents',)) as ws:
        _paper(ws)
        main = _open(ws)
        _main_socket(main)
        _file(main, _PDF)
        initial = _saved(main, _PDF, lambda: _pdf_scroll(main, 3), view='pdf')
        initial_width = main.locator(_TERM).bounding_box()['width']
        prefs = _preferences(main)
        child = _popup(main, main.locator('#pvpop').click, {'pop': '1', 'path': _PDF})
        _active(child, _PDF)
        _pdf_at(child, 3, .5)
        child.locator('#pvpop').wait_for(state='hidden')
        child.locator('#files-pane').wait_for(state='visible')
        child.locator('#preview-pane').wait_for(state='visible')
        assert child.locator('#gutter-files').is_visible()
        main.locator('body.pv-popped').wait_for(state='attached')
        main.locator('#preview-pane').wait_for(state='hidden')
        main.locator('#files-pane').wait_for(state='hidden')
        main.locator('#popout-stub').wait_for(state='visible')
        main.locator('#pvback').wait_for(state='visible')
        assert main.locator(_TITLE).text_content() != _PDF, 'main still owns the active preview'
        _until(main, lambda: main.locator(_TERM).bounding_box()['width'] > initial_width + 200,
               'xterm itself to re-fit in the enlarged terminal')
        assert _preferences(main) == prefs
        _lease_free(main, child)
        # The same detached window switches from two panes to a single full-width
        # pane and back, without reclaiming a terminal lease or changing main prefs.
        child.set_viewport_size({'width': 760, 'height': 900})
        child.locator('#files-pane').wait_for(state='hidden')
        assert child.locator('#gutter-files').is_hidden()
        preview_width = child.locator('#preview-pane').bounding_box()['width']
        assert abs(preview_width - child.locator('#ws-main').bounding_box()['width']) <= 1
        child.set_viewport_size({'width': 1440, 'height': 900})
        child.locator('#files-pane').wait_for(state='visible')
        newer = _saved(child, _PDF, lambda: _pdf_scroll(child, 6), view='pdf', after=initial['t'])
        assert newer['pos']['at']['page'] == 6

        main.reload(wait_until='domcontentloaded')  # Reacquire via the real channel, not window reference.
        _main_socket(main)
        main.locator('#pvback').wait_for(state='visible', timeout=12_000)
        assert main.locator('#preview-pane').is_hidden() and main.locator(_TITLE).text_content() != _PDF
        with child.expect_event('close', timeout=12_000):
            main.locator('#pvback').click()
        _active(main, _PDF)
        _pdf_at(main, 6, .5)
        assert main.locator('#files-pane').is_visible() and main.locator('#pvback').is_hidden()
        assert main.locator('body.pv-popped').count() == 0
        assert _preferences(main) == prefs
        assert main.evaluate('__originalTerminalSocket.readyState === WebSocket.OPEN')
        mobile = _open(ws, 'open_mobile_page', viewport=(393, 852))
        mobile.locator('#tabs [data-pane="preview"]').tap()
        _active(mobile, _PDF)
        assert mobile.evaluate("innerWidth === 393 && matchMedia('(pointer: coarse)').matches")
        assert mobile.locator('html').evaluate("el => el.classList.contains('ws-popout-off')")
        assert mobile.locator('#pvpop').is_hidden(), 'phone preview must not offer a popup in auto mode'
        _no_traffic_outside(ws)


@pytest.mark.parametrize('navigation', ['file', 'directory-and-file', 'directory-only'])
def test_edge_popreload_preserves_current_file_and_directory(edge_workspace, navigation):
    with edge_workspace(enable=('documents',)) as ws:
        ws.write_document('main.md', 'Initial manual')
        ws.write_document('other.md', 'Other document')
        (ws.docs / 'folder').mkdir()
        (ws.docs / 'folder' / 'inner.md').write_text('# Inner chapter', encoding='utf-8')
        child = _open(ws, path='/?pop=1&path=main.md&name=main.md')
        _active(child, 'main.md')
        expected_name, expected_path = 'main.md', 'main.md'
        if navigation == 'file':
            _file(child, 'other.md')
            expected_name, expected_path = 'other.md', 'other.md'
        else:
            child.locator('button[data-kind="dir"][data-rel="folder"]').click()
            child.locator('[data-crumb="folder"]').wait_for(state='visible')
            if navigation == 'directory-and-file':
                _file(child, 'folder/inner.md')
                expected_name, expected_path = 'inner.md', 'folder/inner.md'
            else:
                assert child.locator(_TITLE).inner_text() == 'main.md', 'P3 must not open a new file'
        def url_updated():
            params = parse_qs(urlsplit(child.url).query)
            return params.get('path') == [expected_path] and params.get('dir', []) == (
                [] if navigation == 'file' else ['folder'])
        _until(child, url_updated, 'popout URL to retain browsing state before refresh')
        child.reload(wait_until='domcontentloaded')
        _active(child, expected_name)
        if navigation != 'file':
            child.locator('[data-crumb="folder"]').wait_for(state='visible')
            assert child.locator('button[data-rel="folder/inner.md"]').is_visible()
        assert url_updated()
        _no_traffic_outside(ws)


def test_edge_autoboth_uses_measured_width_and_respects_manual_layout(edge_workspace):
    with edge_workspace(enable=('documents',), stub=_translation) as ws:
        _paper(ws)
        main = _open(ws, viewport=(1600, 900))
        _file(main, _PDF)
        _translate(main)
        assert main.locator('#preview-pane').bounding_box()['width'] < 720
        assert main.locator('#pvlay').is_hidden() and main.locator('#pvtr').is_visible()
        _widen_preview(main, 830)
        _mode(main, 'both')
        assert main.locator('#pvtr').is_hidden()
        _widen_preview(main, 550)
        _mode(main, 'zh')
        _widen_preview(main, 830)
        _mode(main, 'both')
        main.locator('#pvlay [data-v="zh"]').click()
        _mode(main, 'zh')
        _widen_preview(main, 550)
        assert main.locator('#pvlay').is_hidden() and main.locator('#pvtr').is_visible()
        _widen_preview(main, 830)
        _mode(main, 'zh')
        main.locator('#pvlay [data-v="both"]').click()
        _mode(main, 'both')
        _widen_preview(main, 550)
        _mode(main, 'zh')
        _widen_preview(main, 830)
        _mode(main, 'both')

        # Test both exact sides of the breakpoint on a terminal-free single pane.
        narrow = _open(ws, 'open_second_device', path=f'/?pop=1&path={_PDF}&name={_PDF}', viewport=(719, 900))
        _active(narrow, _PDF)
        assert narrow.locator('.ws-preview-view').evaluate('e => e.clientWidth') == 719
        _translate(narrow)
        narrow.set_viewport_size({'width': 720, 'height': 900})
        assert narrow.locator('.ws-preview-view').evaluate('e => e.clientWidth') == 720
        _mode(narrow, 'both')
        narrow.set_viewport_size({'width': 719, 'height': 900})
        _mode(narrow, 'zh')
        narrow.set_viewport_size({'width': 800, 'height': 900})
        _mode(narrow, 'both')
        samples = narrow.evaluate(r"""async () => {
            const seen = [];
            for (let i = 0; i < 8; i++) {
                seen.push(document.querySelector('.tp-wrap').dataset.show);
                await new Promise(r => setTimeout(r, 125));
            }
            return seen;
        }""")
        assert samples == ['both'] * len(samples), samples
        narrow.locator('#pvlay [data-v="zh"]').click()
        _mode(narrow, 'zh')
        for width in (600, 800):
            narrow.set_viewport_size({'width': width, 'height': 900})
            _mode(narrow, 'zh')
        _no_traffic_outside(ws)


_ALIGN_P1 = (
    'Alpha opens the passage in the original document. ' * 3,
    'Bravo makes a deliberately long passage so proportional positions are not aligned. ' * 5,
    'Charlie is the next paragraph. ' * 4,
    'Delta begins a sentence which will cross the page boundary, including the source passage '
    'and the translated passage, and must be joined at the next page, continuing with the',
)
_ALIGN_P2 = (
    'Continuation begins the next page, ' + 'describing how independent readings can share a location, ' * 13
    + 'and eventually the sentence reaches a proper ending.',
    'Echo begins the first complete paragraph on the second page. ' * 4,
    'Foxtrot describes the visible alignment and tracked reading position. ' * 5,
    'Golf finishes the academic paper and provides enough content for a useful final paragraph. ' * 5,
)


def _alignment_pdf(ws):
    import pymupdf

    with pymupdf.open() as pdf:
        for n, paragraphs in enumerate((_ALIGN_P1, _ALIGN_P2), start=1):
            page = pdf.new_page(width=520, height=740)
            y = 315 if n == 1 else 55  # Uneven source whitespace is essential: linear ratios must fail.
            for paragraph in paragraphs:
                for row in textwrap.wrap(paragraph, width=55):
                    page.insert_text((40, y), row, fontsize=11)
                    y += 14
                y += 15
            assert y < 740
        pdf.save(ws.docs / 'alignment.pdf')


def _alignment_transcript(layer):
    page_two = layer.lstrip().startswith('Continuation')
    return '\n\n'.join(f'@@B\n{"[[PAGE-CONT]]" if page_two and i == 0 else ""}{paragraph}'
                       for i, paragraph in enumerate(_ALIGN_P2 if page_two else _ALIGN_P1))


def _block_translation(block):
    key = block.replace('[[PAGE-CONT]]', '').split(maxsplit=1)[0]
    labels = {
        'Alpha': '甲段：' + '这是译文的上边距，确保后面的锚点不会被视口上沿夹住。' * 24,
        'Bravo': '乙段：这是长英文段落的短译文。',
        'Charlie': '丙段：接下来是跨页句。',
        'Delta': '丁段：这句话跨页，我们保留自己的开头，' + '检查两边在真实视口中的阅读位置，' * 6
                 + '然后对齐译文的段落边界，' + ('上页多译的重复措辞，' * 7 if 'Continuation' in block else ''),
        'Continuation': '[[PAGE-CONT]]然后对齐译文的段落边界，这份续文恰好一份，继续到原句的结尾。',
        'Echo': '戊段：第二页的独立段落。',
        'Foxtrot': '己段：检查译文的锚线。',
        'Golf': '庚段：' + '这是译文的下边距，确保后面的锚点不会被视口下沿夹住。' * 35,
    }
    return labels.get(key, f'译文记录 {block}')


def test_edge_pvalign_both_draggable_split_and_paragraph_weld(edge_workspace):
    with edge_workspace(enable=('documents',), stub=_translation) as ws:
        _alignment_pdf(ws)
        page = _open(ws, path='/?pop=1&path=alignment.pdf&name=alignment.pdf', viewport=(1500, 660))
        _active(page, 'alignment.pdf')
        page.locator('#pvtr').click(timeout=12_000)
        _mode(page, 'both')
        source, translation = page.locator(_RENDERED), page.locator(_FLOW)
        split = page.locator('#tpsplit')
        split.wait_for(state='visible')
        left_width, right_width = (el.bounding_box()['width'] for el in (source, translation))
        assert abs(left_width - right_width) <= 12
        _drag(page, '#tpsplit', 120)
        _until(page, lambda: source.bounding_box()['width'] >= left_width + 100, 'actual wider left pane')
        assert translation.bounding_box()['width'] <= right_width - 100
        assert float(page.evaluate("localStorage.getItem('tp:split')")) > 55

        # The continuation must live inside the previous page's paragraph exactly once.
        weld = translation.locator('.tp-join-end .tp-weld')
        weld.filter(has_text='这份续文恰好一份').wait_for(timeout=25_000)
        assert weld.count() == 1
        translated_text = translation.locator('.tp-zh').all_inner_texts()
        assert '\n'.join(translated_text).count('这份续文恰好一份') == 1, translated_text
        assert '上页多译的重复措辞' not in '\n'.join(translated_text), translated_text
        assert '丁段：这句话跨页' in weld.locator('..').inner_text()
        for english, chinese in (('Bravo', '乙段'), ('Charlie', '丙段'), ('Echo', '戊段'), ('Foxtrot', '己段')):
            _scroll(page, source, '.textLayer span', english)
            _aligned(page, translation, '.tp-blk > p', chinese)
        for english, chinese in (('Bravo', '乙段'), ('Echo', '戊段')):
            _scroll(page, translation, '.tp-blk > p', chinese)
            _aligned(page, source, '.textLayer span', english)
        _scroll(page, source, '.textLayer span', 'Continuation')
        _aligned(page, translation, '.tp-weld', '然后对齐译文的段落边界')
        _no_traffic_outside(ws)


_EDITOR = b'''<!doctype html><html><head><title>Fixture editor</title>
<style>
body { margin: 0; font: 14px sans-serif; }
.titlebar { height: 38px; display: flex; justify-content: space-between; align-items: center; }
.titlebar-right { display: flex; align-items: center; height: 100%; padding: 0 12px; }
</style></head><body>
<header class="part titlebar"><div class="titlebar-left">Editor</div><div class="titlebar-right">Tools</div></header>
<p>Isolated editor fixture</p><script>
window.fixtureHostModes = [];
addEventListener('message', event => {
    if (event.source !== parent) return;
    if (event.data === 'ws-code-handover') parent.postMessage('ws-code-handed', '*');
    if (event.data?.ws === 'code-host') fixtureHostModes.push(event.data.win);
});
</script></body></html>'''


def _panel_backend(handler):
    if handler.path == '/' and handler.command == 'GET':
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/html; charset=utf-8')
        handler.send_header('Content-Length', str(len(_EDITOR)))
        handler.end_headers()
        handler.wfile.write(_EDITOR)
    else:
        _stub_json(handler, {})


def _loopback_proxies(ws, page):
    # Public deployments derive a proxy port from an offset; with --port 0 the
    # listeners are independent. Forward only these browser requests to the
    # harness-owned proxy, never to the incidental port implied by the offset.
    from mpworkspace.proxy import default_subport_specs

    host, port = ws.url.rsplit(':', 1)
    for spec in default_subport_specs():
        alias = f'{host}:{int(port) + spec.port_offset}'
        proxy = ws.proxy_urls[f'proxy-{spec.name}']
        if alias == proxy:
            continue

        def resolve(route, request, source=alias, target=proxy):
            response = route.fetch(url=target + request.url[len(source):], max_redirects=0, timeout=5_000)
            route.fulfill(response=response)

        page.context.route(alias + '/**', resolve)


def test_edge_service_popup_lease_free_blocked_close_and_pull(edge_workspace):
    with edge_workspace(enable=('control-panel',), proxies=True, stub=_panel_backend) as ws:
        ws.write_document('panel.md', 'Panel replacement must not steal the preview')
        main = ws.open_page(path=None)
        _loopback_proxies(ws, main)
        main.goto(ws.url, wait_until='domcontentloaded')
        _file(main, 'panel.md')
        _main_socket(main)
        toggle = main.locator('#toggle-control-panel')
        panel = main.locator('#control-panel-pane')
        toggle.click()
        main.locator('.cp-tabs [data-v="hosts"]').click()
        child = _popup(main, main.locator('#svcpop').click, {'win': 'svc', 'v': 'hosts'})
        child.locator('#control-panel-pane').wait_for(state='visible')
        _until(main, lambda: 'winout' in (toggle.get_attribute('class') or ''), 'standalone service claim')
        assert panel.is_hidden() and main.locator(_TITLE).inner_text() == 'panel.md'
        assert child.locator('.cp-tabs [data-v="hosts"]').get_attribute('aria-selected') == 'true'
        assert child.locator('#svcpop').is_hidden()
        _lease_free(main, child)

        child.evaluate("() => { window.__closeAttempts = 0; window.close = () => { ++window.__closeAttempts; }; }")
        toggle.click()
        child.locator('#window-retired').wait_for(state='visible', timeout=12_000)
        assert child.evaluate('__closeAttempts') == 1 and not child.is_closed()
        assert child.locator('#control-panel-pane').is_hidden()
        panel.wait_for(state='visible')
        assert main.locator('.cp-tabs [data-v="hosts"]').get_attribute('aria-selected') == 'true'
        assert 'winout' not in (toggle.get_attribute('class') or '')
        child.locator('#window-continue').click()
        child.locator('#control-panel-pane').wait_for(state='visible')
        child.locator('#window-retired').wait_for(state='hidden')
        _until(main, panel.is_hidden, 'service claim after continue')
        _lease_free(main, child)
        _no_traffic_outside(ws)


def test_edge_code_popup_lease_free_hands_over_before_blocked_close(edge_workspace):
    with edge_workspace(enable=('control-panel',), proxies=True, stub=_panel_backend) as ws:
        main = _open(ws)
        _main_socket(main)
        _loopback_proxies(ws, main)
        main.locator('#toggle-control-panel').click()
        tab = main.locator('.cp-tabs [data-v="code"]')
        tab.click()
        main_frame = main.locator('.cp-codeframe')
        editor = main_frame.content_frame.locator('p').filter(has_text='Isolated editor fixture')
        editor.wait_for(state='visible')
        main.evaluate(r"""() => {
            window.__editorInitialAck = 0;
            addEventListener('message', e => {
                if (e.source === document.querySelector('.cp-codeframe').contentWindow && e.data === 'ws-code-handed') {
                    ++window.__editorInitialAck;
                }
            });
        }""")
        child = _popup(main, main_frame.content_frame.locator('.ws-code-p').click, {'win': 'code'})
        child_frame = child.locator('.cp-codeframe')
        child_frame.content_frame.locator('p').filter(has_text='Isolated editor fixture').wait_for(state='visible')
        _until(main, lambda: 'winout' in (tab.get_attribute('class') or ''), 'standalone editor claim')
        embedded_pop = child_frame.content_frame.locator('.ws-code-p')
        # Record before retiring, but check at the end so a toolbar regression
        # cannot prevent exercising the actual two-way editor handoff.
        child.wait_for_load_state('load')
        can_repop = embedded_pop.is_visible()
        host_modes = child_frame.content_frame.locator('body').evaluate('() => window.fixtureHostModes.slice()')
        assert main.evaluate('__editorInitialAck') == 1 and main.locator('.cp-code').is_hidden()
        _lease_free(main, child)

        child.evaluate(r"""() => {
            window.__handoff = [];
            addEventListener('message', e => {
                if (e.source === document.querySelector('.cp-codeframe').contentWindow && e.data === 'ws-code-handed') {
                    window.__handoff.push('ack');
                }
            });
            window.close = () => window.__handoff.push('attempted-close');
        }""")
        tab.click()
        child.locator('#window-retired').wait_for(state='visible', timeout=12_000)
        assert child.evaluate('__handoff') == ['ack', 'attempted-close']
        assert child_frame.get_attribute('src') is None and not child.is_closed()
        editor.wait_for(state='visible')
        assert 'winout' not in (tab.get_attribute('class') or '')
        child.locator('#window-continue').click()
        child_frame.content_frame.locator('p').filter(has_text='Isolated editor fixture').wait_for(state='visible')
        _until(main, lambda: main.locator('.cp-code').is_hidden(), 'editor claim after continue')
        _lease_free(main, child)
        _no_traffic_outside(ws)
        assert not can_repop, f'standalone editor still offers nested popout; code-host modes: {host_modes}'
