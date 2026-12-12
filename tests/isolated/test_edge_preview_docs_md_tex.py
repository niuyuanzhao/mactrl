"""Suite 7: Markdown, isolated originals, and TeX in the documents-only Edge workspace."""

from __future__ import annotations

from collections import Counter
from importlib.util import find_spec
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

import pytest

from _edge_harness import expect_terminal_connected


_TITLE = '#preview-pane [data-role="preview-title"]'
_SOURCE = '#preview-pane pre[data-role="preview-source"]'
_MARKDOWN = '#preview-pane [data-role="preview-rendered"] > .mdview'
_FRAME = '#preview-frame'
_FLOW = '#preview-pane .tp-flow'
_READ_LINE = 0.35
_MERMAID_VENDOR = '/static/vendor/dist/mermaid.min.js'


def _open_document(page, name):
    from playwright.sync_api import expect

    page.locator(f'#files-pane button[data-rel="{name}"]').click()
    expect(page.locator(_TITLE)).to_have_text(name.rsplit('/', 1)[-1])


def _exact_source(page, text):
    from playwright.sync_api import expect

    expect(page.locator(_SOURCE)).to_be_visible()
    # Playwright's text matcher collapses whitespace; indentation and the final newline matter.
    assert page.locator(_SOURCE).text_content() == text


def test_markdown_preview_renders_math_code_and_academic_table_then_toggles_source(edge_workspace):
    from playwright.sync_api import expect

    code = 'if [ "$a" = "$b" ]; then\n  printf "%s\\n" "$HOME"\nfi'
    markdown = (
        '# Experiment results\n\n'
        'The energy is $E = mc^2$ in this sentence.\n\n'
        '$$\\sum_{i=1}^{n} x_i$$\n\n'
        f'```sh\n{code}\n```\n\n'
        '| Estimator | Score |\n| :--- | ---: |\n| Baseline | 0.84 |\n| Candidate | 0.96 |\n'
    )
    with edge_workspace(enable=('documents',)) as ws:
        (ws.docs / 'results.md').write_text(markdown, encoding='utf-8')
        page = ws.open_page()
        _open_document(page, 'results.md')
        rendered = page.locator(_MARKDOWN)
        expect(rendered.get_by_role('heading', name='Experiment results')).to_be_visible()
        expect(rendered.locator('p .katex .katex-html')).to_be_visible()
        expect(rendered.locator('.katex-display .katex-html')).to_be_visible()
        expect(rendered.locator('.katex-error, .tp-math-err')).to_have_count(0)
        assert rendered.locator('pre > code.language-sh').text_content() == code
        table = rendered.locator('.tp-tablewrap > table')
        expect(table.locator('thead th')).to_have_text(['Estimator', 'Score'])
        expect(table.locator('tbody td')).to_have_text(['Baseline', '0.84', 'Candidate', '0.96'])
        expect(table).to_have_css('border-collapse', 'collapse')
        for edge in ('top', 'bottom'):
            expect(table).to_have_css(f'border-{edge}-style', 'solid')
            expect(table).not_to_have_css(f'border-{edge}-width', '0px')
        expect(table.locator('thead th').first).to_have_css('border-bottom-style', 'solid')
        expect(table.locator('tbody td').nth(1)).to_have_css('text-align', 'right')

        source_button = page.locator('[data-preview-mode="source"]')
        rendered_button = page.locator('[data-preview-mode="rendered"]')
        expect(rendered_button).to_have_attribute('aria-pressed', 'true')
        source_button.click()
        expect(source_button).to_have_attribute('aria-pressed', 'true')
        _exact_source(page, markdown)
        expect(rendered).to_be_hidden()
        rendered_button.click()
        expect(rendered_button).to_have_attribute('aria-pressed', 'true')
        expect(rendered.locator('.katex-display')).to_be_visible()
        expect(page.locator(_SOURCE)).to_be_hidden()


@pytest.mark.parametrize('vendor_unavailable', [False, True], ids=['as-installed', 'vendor-unavailable'])
def test_markdown_mermaid_has_diagram_or_readable_source(edge_workspace, vendor_unavailable):
    from playwright.sync_api import expect

    diagram = 'graph TD\n  A[Start] --> B[Finish]'
    with edge_workspace(enable=('documents',)) as ws:
        (ws.docs / 'diagram.md').write_text(f'# Diagram\n\n```mermaid\n{diagram}\n```\n', encoding='utf-8')
        page = ws.open_page()
        installed = (Path(__file__).resolve().parents[2] / 'packages' / 'web'
                     / _MERMAID_VENDOR.removeprefix('/static/')).is_file()
        # Workspace may append an asset-version query to the vendor URL.
        def is_vendor(url):
            return url.startswith(ws.url + '/') and urlsplit(url).path == _MERMAID_VENDOR

        if vendor_unavailable:
            page.route(is_vendor, lambda route: route.fulfill(status=404, body=''))
        with page.expect_response(lambda r: is_vendor(r.url)) as vendor:
            _open_document(page, 'diagram.md')
        rendered = page.locator(_MARKDOWN)
        expect(rendered.get_by_role('heading', name='Diagram')).to_be_visible()
        block = rendered.locator('.tp-mermaid')
        expect(block).to_be_visible()
        if installed and not vendor_unavailable:
            assert vendor.value.ok, f'Installed Mermaid returned HTTP {vendor.value.status}'
            expect(block.locator('svg')).to_be_visible(timeout=10_000)
            expect(block.locator('svg')).to_contain_text('Finish')
            block.locator('summary').click()
        else:
            expect(block).to_have_attribute('data-mmd-state', 'err')
            expect(block.locator('svg')).to_have_count(0)
        expect(block.locator('pre code')).to_be_visible()
        assert block.locator('pre code').text_content() == diagram


def test_markdown_active_markup_stays_inert_in_rendered_and_source_views(edge_workspace):
    from playwright.sync_api import expect

    # Document-local sentinels only: no external requests, privileges, or application data.
    markdown = '''# Safe academic notes

<details open><summary>Supplement</summary><p>Benign embedded HTML.</p></details>

<script>globalThis.__mdScriptRan = true</script>

<iframe srcdoc="<script>globalThis.__mdSrcdocRan = true</script>"></iframe>

<img src="missing-fixture.png" alt="Unavailable illustration" onerror="globalThis.__mdErrorRan = true">

<a href="javascript:void(globalThis.__mdLinkRan=true)">Inert HTML link</a>

[Inert Markdown link](javascript:void(0))

Literal prose: only=true and javascript: The Good Parts.
'''
    with edge_workspace(enable=('documents',)) as ws:
        (ws.docs / 'safe.md').write_text(markdown, encoding='utf-8')
        page = ws.open_page()
        _open_document(page, 'safe.md')
        rendered = page.locator(_MARKDOWN)
        expect(rendered.get_by_text('Benign embedded HTML.')).to_be_visible()
        expect(rendered).to_contain_text('Literal prose: only=true and javascript: The Good Parts.')
        expect(rendered).to_contain_text('Inert Markdown link')
        expect(rendered.locator('script, iframe, [srcdoc], [onerror], [href^="javascript:" i]')).to_have_count(0)
        rendered.get_by_text('Inert HTML link', exact=True).click()
        expect(rendered.locator('.mdimg-miss')).to_have_text('Unavailable illustration')
        page.locator('[data-preview-mode="source"]').click()
        _exact_source(page, markdown)
        expect(page.locator(_SOURCE).locator('*')).to_have_count(0)
        page.locator('[data-preview-mode="rendered"]').click()
        expect(rendered.get_by_text('Benign embedded HTML.')).to_be_visible()
        expect(page.locator('iframe')).to_have_count(1)
        assert page.evaluate('''() => ['__mdScriptRan', '__mdSrcdocRan', '__mdErrorRan', '__mdLinkRan']
            .every(key => !Object.hasOwn(window, key))''')
        assert page.url == ws.url + '/'


_RECORD_FRAME = '''() => {
  window.frameReports = [];
  window.addEventListener('message', event => {
    const frame = document.querySelector('#preview-frame');
    if (event.source === frame?.contentWindow && event.data?.ws === 'fh') {
      window.frameReports.push({...event.data, origin: event.origin});
    }
  });
}'''


def _assert_isolated_frame(page):
    from playwright.sync_api import expect

    expect(page.locator('iframe')).to_have_count(1)
    frame = page.locator(_FRAME)
    expect(frame).to_be_visible()
    expect(frame).to_have_attribute('sandbox', 'allow-scripts')
    expect(frame).to_have_attribute('src', re.compile(r'^/api/raw/'))
    assert frame.evaluate('el => el.contentDocument === null')
    assert frame.content_frame.locator('body').evaluate('() => window.origin') == 'null'


def _external_page(handler):
    if handler.command != 'GET' or handler.path != '/external-fixture':
        handler.send_error(404)
        return
    body = b'<!doctype html><h1>External loopback fixture</h1>'
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/html; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def test_html_framehelper_reads_real_scroll_and_dispatches_trusted_links(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=('documents',), stub=_external_page) as ws:
        external_url = ws.stub_url + '/external-fixture'
        (ws.docs / 'site').mkdir()
        (ws.docs / 'site' / 'index.html').write_text(
            '<!doctype html><html><head><style>p { height: 48px; margin: 0 }</style></head><body>'
            '<h1>Isolated field notes</h1>'
            f'<a href="{external_url}">Open external fixture</a> '
            '<a href="next.html">Open next document</a> '
            + ''.join(f'<p>Survey observation {i:02}</p>' for i in range(60))
            + '</body></html>', encoding='utf-8',
        )
        (ws.docs / 'site' / 'next.html').write_text('<h1>Next field note</h1>', encoding='utf-8')
        page = ws.open_page()
        page.evaluate(_RECORD_FRAME)
        page.locator('#files-pane button[data-rel="site"]').click()
        with page.expect_response(lambda r: '/api/raw/' in r.url and r.url.endswith('/index.html')) as original:
            _open_document(page, 'site/index.html')
        assert original.value.ok
        _assert_isolated_frame(page)
        frame = page.locator(_FRAME)
        original_src = frame.get_attribute('src')
        frame_dom = frame.content_frame
        expect(frame_dom.get_by_role('heading', name='Isolated field notes')).to_be_visible()
        page.wait_for_function("frameReports.some(e => e.t === 'ready' && e.origin === 'null' && e.blocks >= 61)")
        page.wait_for_function("frameReports.some(e => e.t === 'pos' && e.source === 'prog' && e.origin === 'null')")

        frame_dom.locator('p').first.hover()
        page.mouse.wheel(0, 760)
        moved = page.wait_for_function('''() => frameReports.find(e => e.t === 'pos' && e.origin === 'null'
            && e.source === 'user' && e.b > 10 && /^Survey observation /.test(e.sig))''').json_value()
        anchored = frame_dom.locator(f'[data-ws-b="{moved["b"]}"]')
        expect(anchored).to_have_text(moved['sig'])
        assert 0 <= moved['rel'] <= 1
        assert anchored.evaluate('el => el.ownerDocument.defaultView.scrollY') > 0

        # The different-origin URL is served by the harness; no internet navigation is needed.
        with page.context.expect_page() as new_tab:
            frame_dom.get_by_role('link', name='Open external fixture').click()
        external = new_tab.value
        expect(external).to_have_url(external_url)
        expect(external.get_by_role('heading', name='External loopback fixture')).to_be_visible()
        assert external.evaluate('window.opener === null')
        external.close()
        assert page.evaluate('url => frameReports.some(e => e.t === "ext" && e.url === url && e.origin === "null")',
                             external_url)
        expect(frame).to_have_attribute('src', original_src)
        assert frame_dom.locator('body').evaluate('() => location.pathname') == original_src

        frame_dom.get_by_role('link', name='Open next document').click()
        expect(page.locator(_TITLE)).to_have_text('next.html')
        expect(page.locator('#pvstrip [data-file-id]').filter(has_text='next.html')).to_be_visible()
        expect(frame_dom.get_by_role('heading', name='Next field note')).to_be_visible()
        expect(frame).not_to_have_attribute('src', original_src)
        assert page.evaluate("frameReports.some(e => e.t === 'open' && e.rel === 'next.html' && e.origin === 'null')")
        _assert_isolated_frame(page)
        expect_terminal_connected(page)
        assert page.url == ws.url + '/'


def test_notebook_original_is_converted_in_the_same_sandbox(edge_workspace):
    from playwright.sync_api import expect

    if find_spec('nbconvert') is None:
        pytest.skip('nbconvert is not installed in the harness Python')
    notebook = {'nbformat': 4, 'nbformat_minor': 5, 'metadata': {}, 'cells': [
        {'id': 'overview', 'cell_type': 'markdown', 'metadata': {}, 'source': ['# Notebook field report']},
        {'id': 'sample', 'cell_type': 'code', 'metadata': {}, 'execution_count': 1,
         'source': ['print("Not the recorded output")'],
         'outputs': [{'output_type': 'stream', 'name': 'stdout', 'text': ['Recorded observations only\n']}]},
    ]}
    with edge_workspace(enable=('documents',)) as ws:
        (ws.docs / 'report.ipynb').write_text(json.dumps(notebook), encoding='utf-8')
        page = ws.open_page()
        page.evaluate(_RECORD_FRAME)
        _open_document(page, 'report.ipynb')
        frame = page.frame_locator(_FRAME)
        expect(frame.get_by_role('heading', name='Notebook field report')).to_be_visible(timeout=25_000)
        expect(frame.get_by_text('Recorded observations only', exact=True)).to_be_visible()
        _assert_isolated_frame(page)
        page.wait_for_function("frameReports.some(e => e.t === 'ready' && e.origin === 'null' && e.blocks >= 2)")


def _translation_stub(handler):
    if handler.command != 'POST' or handler.path != '/v1/messages':
        handler.send_error(404)
        return
    handler.rfile.read(int(handler.headers['Content-Length']))
    body = json.dumps({'content': [{'type': 'text', 'text': '这是隔离测试使用的译文。'}]}).encode()
    handler.send_response(200)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


_TEX = r'''\documentclass{article}
\usepackage{amsmath}
\usepackage{hyperref}
\begin{document}
\section{Introduction}\label{sec:intro}
Measured confidence remains stable with \textbf{paired samples} and $x_i$ near unity.

% Private annotation with a stray $ delimiter.
\iffalse Hidden discarded draft. \fi

\begin{equation}\label{eq:sum}
y = x + z
\end{equation}

Section \ref{sec:intro} and Eq. \eqref{eq:sum} report the measured confidence.

\begin{tabular}{lr}
Method & Score \\
Baseline & 84 \\
Candidate & 96 \\
\end{tabular}
\end{document}
'''


def _tools():
    path = '/Library/TeX/texbin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'
    latexmk = shutil.which('latexmk', path=path)
    pdftotext = shutil.which('pdftotext', path=path)
    if not latexmk or not pdftotext:
        pytest.skip('latexmk and pdftotext are required for the independent TeX oracle')
    return path, latexmk, pdftotext


def _compile_oracle(ws, tools):
    path, latexmk, pdftotext = tools
    oracle = ws.cache / 'independent-oracle'
    oracle.mkdir()
    (oracle / 'oracle.tex').write_text(_TEX, encoding='utf-8')
    env = {'HOME': str(ws.home), 'PATH': path, 'TMPDIR': str(ws.root / 'tmp'), 'openout_any': 'p'}
    compile_run = subprocess.run(
        [latexmk, '-norc', '-pdf', '-interaction=nonstopmode', '-halt-on-error', '-no-shell-escape', 'oracle.tex'],
        cwd=oracle, env=env, capture_output=True, text=True, timeout=45,
    )
    assert compile_run.returncode == 0, compile_run.stdout[-3000:] + compile_run.stderr[-1000:]
    return subprocess.run([pdftotext, '-nopgbrk', 'oracle.pdf', '-'], cwd=oracle, env=env,
                          capture_output=True, text=True, timeout=10, check=True).stdout


def test_tex_source_and_parsed_preview_match_independent_compiler_oracle(edge_workspace):
    from playwright.sync_api import expect

    tools = _tools()
    with edge_workspace(enable=('documents',), stub=_translation_stub) as ws:
        (ws.docs / 'paper.tex').write_text(_TEX, encoding='utf-8')
        oracle = _compile_oracle(ws, tools)
        expected_words = Counter(re.findall(r'[A-Za-z]{3,}', oracle.lower()))
        assert expected_words['confidence'] == 2 and expected_words['candidate'] == 1
        page = ws.open_page()
        _open_document(page, 'paper.tex')
        _exact_source(page, _TEX)
        translate = page.locator('#pvtr')
        with page.expect_response(lambda r: urlsplit(r.url).path == '/api/texbuild', timeout=45_000) as build:
            translate.click()
        result = build.value.json()
        assert build.value.ok and result['ok'] and result['source'] == 'compiled', result
        flow = page.locator(_FLOW)
        expect(flow).to_be_visible()
        heading = flow.locator('.tp-src h2')
        expect(heading).to_have_text('1 Introduction')
        expect(flow.locator('.tp-src .katex')).to_be_visible()
        expect(flow.locator('.tp-src strong')).to_have_text('paired samples')
        expect(flow.locator('.tp-raw table th')).to_have_text(['Method', 'Score'])
        expect(flow.locator('.tp-raw table td')).to_have_text(['Baseline', '84', 'Candidate', '96'])
        reference = 'Section 1 and Eq. (1) report the measured confidence.'
        assert reference in ' '.join(oracle.split())
        expect(flow.get_by_text(reference, exact=True)).to_be_visible()
        equation = flow.locator('.tp-raw .katex-display')
        expect(equation).to_be_visible()
        expect(equation.locator('.katex-tag')).to_have_text('(1)')
        # Compare the reader's English prose, not the deterministic translation, notes, or rendered formulae.
        printed = flow.evaluate('''el => [...el.querySelectorAll('.tp-unit > .tp-src, .tp-raw')].map(node => {
          const copy = node.cloneNode(true);
          copy.querySelectorAll('.katex, .katex-display').forEach(math => math.remove());
          copy.querySelectorAll('th, td').forEach(cell => cell.append(' '));
          return copy.textContent;
        }).join(' ')''')
        reader_words = Counter(re.findall(r'[A-Za-z]{3,}', printed.lower()))
        assert reader_words == expected_words, {'missing': expected_words - reader_words,
                                                  'extra': reader_words - expected_words}
        expect(flow).not_to_contain_text('Hidden discarded draft')
        assert sorted(p.name for p in ws.docs.iterdir()) == ['paper.tex']
        translate.click()
        _exact_source(page, _TEX)
        expect(flow).to_be_hidden()


# Use viewport geometry as the oracle, not implementation getters for the saved mark.
# A source Range and a parsed unit are two ways to find the same unique fixture passage.
_TEX_ANCHOR_GEOMETRY = '''(box, {text, line, move}) => {
  let target;
  if (box.tagName === 'PRE') {
    const node = box.firstChild;
    const at = node?.textContent.indexOf(text) ?? -1;
    if (at < 0) return null;
    target = document.createRange();
    target.setStart(node, at);
    target.setEnd(node, at + text.length);
  } else {
    const src = [...box.querySelectorAll('.tp-src')].find(node => node.textContent.includes(text));
    if (!src) return null;
    target = src.closest('.tp-unit');
  }
  const y = box.getBoundingClientRect().top + box.clientHeight * line;
  let rect = target.getBoundingClientRect();
  if (move) {
    box.scrollTop += (rect.top + rect.bottom) / 2 - y;
    rect = target.getBoundingClientRect();
  }
  return {inside: rect.top <= y + 2 && rect.bottom >= y - 2, top: box.scrollTop, height: box.clientHeight};
}'''


@pytest.mark.parametrize('view', ['source', 'parsed-preview'])
def test_tex_reload_restores_the_same_passage_after_text_is_inserted_before_it(edge_workspace, view):
    from playwright.sync_api import expect

    def passages(label, count):
        return ''.join(f'{label} passage {i:02d} keeps a distinct observation in this document.\n\n'
                       for i in range(count))

    label = 'Unique calibration passage stays here'
    begin = '\\documentclass{article}\n\\begin{document}\n'
    original = begin + passages('Original', 32) + f'{label} for the reading anchor.\n\n' + passages('Trailing', 32) + '\\end{document}\n'
    edited = original.replace(begin, begin + passages('Inserted', 45), 1)
    with edge_workspace(enable=('documents',), stub=_translation_stub) as ws:
        path = ws.docs / 'long.tex'
        path.write_text(original, encoding='utf-8')
        page = ws.open_page()
        _open_document(page, path.name)
        _exact_source(page, original)
        selector = _SOURCE
        if view == 'parsed-preview':
            page.locator('#pvtr').click()
            selector = _FLOW
            expect(page.locator(selector).get_by_text(re.compile('^' + label))).to_be_visible()
        box = page.locator(selector)
        args = {'text': label, 'line': _READ_LINE, 'move': True}
        before = box.evaluate(_TEX_ANCHOR_GEOMETRY, args)
        assert before['inside'] and before['top'] > 0, before

        path.write_text(edited, encoding='utf-8')
        page.locator('[data-action="preview-reload"]').click()
        expect(box).to_be_visible()
        expect(box).to_contain_text('Inserted passage 44')
        args['move'] = False
        placed = page.wait_for_function(f'''({{selector, args}}) => {{
          const box = document.querySelector(selector);
          if (!box?.clientHeight) return false;
          const point = ({_TEX_ANCHOR_GEOMETRY})(box, args);
          return point?.inside && point;
        }}''', arg={'selector': selector, 'args': args}, timeout=8_000).json_value()
        assert placed['top'] - before['top'] > before['height'], (before, placed)
        if view == 'source':
            _exact_source(page, edited)
        else:
            expect(page.locator(_SOURCE)).to_be_hidden()
