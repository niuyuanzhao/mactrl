import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import {
  createFakeDocument, createFakeEventSource, createFakeTimers, createFakeWindow, findAll, jsonResponse, tick,
} from './helpers/fake-dom.mjs';
import { createApiClient } from '../shared/api.js';
import { createLazyMermaidRenderer, createMarkdownDom, mathClose } from '../shared/md-dom.js';
import { divideTables, inspectMath, mathStructureError, normalizeMath, plainTables, planTable } from '../shared/md-rules.js';
import { composePage } from '../translate/stages.js';
import {
  classifyPreviewPath, createDocumentSource, createPdfLibraryLoader, previewFileUrl,
} from '../preview/source.js';
import { PDF_ZOOM_STEPS, createPdfPageView, pageSvgUrl } from '../preview/pdf-pages.js';
import { createCropState, furnitureUrl } from '../preview/pdf-crop.js';
import { fitSpans, markFurniture } from '../preview/text-layer.js';
import {
  TEXT_ZOOM_STEPS, applyTextZoom, createMarkdownHooks, mdResolve, readMarkdownSourcePreference,
  stepTextZoomIndex, writeMarkdownSourcePreference,
} from '../preview/doc-view.js';
import { createFileBrowser } from '../files/browser.js';
import { createOpenFilesController } from '../preview/open-files.js';
import { createPreviewReloadController } from '../preview/reload.js';
import { mountFilesPreviewView } from '../views/files-preview-view.js';
import { createWorkspaceShell } from '../entries/main-entry.js';

const VENDOR_DIST = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'vendor', 'dist');

let markdownItFactory = null;
function loadRealMarkdownIt() {
  if (markdownItFactory) return markdownItFactory;
  const ctx = vm.createContext({ console, setTimeout, clearTimeout, URL, TextDecoder, TextEncoder, atob, btoa });
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.runInContext(fs.readFileSync(path.join(VENDOR_DIST, 'markdown-it.min.js'), 'utf8'), ctx);
  markdownItFactory = ctx.markdownit;
  return markdownItFactory;
}

function createFakeKatex() {
  const katex = {
    calls: [],
    render(tex, el, opts) {
      katex.calls.push({ tex, opts });
      if (tex.includes('\\bad')) throw new Error('KaTeX parse error');
      const span = el.ownerDocument.createElement('span');
      span.className = 'katex';
      span.textContent = tex;
      el.appendChild(span);
    },
  };
  return katex;
}

function inertEl(localName, attrs = {}, children = []) {
  return {
    nodeType: 1,
    localName,
    attributes: Object.entries(attrs).map(([name, value]) => ({ name, value })),
    getAttribute: (k) => (Object.hasOwn(attrs, k) ? attrs[k] : null),
    hasAttribute: (k) => Object.hasOwn(attrs, k),
    childNodes: children,
    textContent: children.map((c) => c.nodeValue ?? c.textContent ?? '').join(''),
    get firstElementChild() { return children.find((c) => c.nodeType === 1) ?? null; },
  };
}
const inertText = (value) => ({ nodeType: 3, nodeValue: value });

function makeMd({ DOMParser = null, renderMermaid = null } = {}) {
  const doc = createFakeDocument();
  const katex = createFakeKatex();
  const md = createMarkdownDom({
    markdownIt: loadRealMarkdownIt(), katex, document: doc, DOMParser, IntersectionObserver: null,
    renderMermaid,
  });
  const host = doc.createElement('div');
  const render = (src, opts) => {
    host.replaceChildren();
    host.appendChild(md.toNodes(src, opts));
    return host;
  };
  return { doc, katex, md, render };
}

const byTag = (root, tag) => findAll(root, (n) => n.tagName === tag.toUpperCase());
const byClass = (root, cls) => findAll(root, (n) => n.classList?.contains?.(cls));

function makeFakePdf({ numPages = 3, width = 600, height = 800, fingerprint = 'fp1' } = {}) {
  const page = (n) => ({
    pageNumber: n,
    getViewport: ({ scale }) => ({ width: width * scale, height: height * scale }),
  });
  const pdfDoc = {
    numPages,
    fingerprints: [fingerprint],
    destroyed: 0,
    getPage: async (n) => page(n),
    destroy() { pdfDoc.destroyed++; },
  };
  class GlobalWorkerOptions { static workerSrc = ''; }
  const getDocumentCalls = [];
  const mod = {
    GlobalWorkerOptions,
    getDocument(src) {
      getDocumentCalls.push(src);
      return { promise: Promise.resolve(pdfDoc), destroy: async () => { pdfDoc.destroyed++; } };
    },
  };
  return { pdfDoc, mod, getDocumentCalls, geometry: Array.from({ length: numPages }, () => ({ width, height })) };
}

class FakeIntersectionObserver {
  static last = null;
  constructor(cb) {
    this.cb = cb;
    this.targets = new Set();
    FakeIntersectionObserver.last = this;
  }
  observe(target) { this.targets.add(target); }
  unobserve(target) { this.targets.delete(target); }
  disconnect() { this.targets.clear(); }
  fire(pairs) { this.cb(pairs.map(([target, isIntersecting]) => ({ target, isIntersecting }))); }
}

function bytesResponse(bytes, headers = {}) {
  return new Response(bytes, { status: 200, headers: { 'Content-Type': 'application/pdf', ...headers } });
}

test('classifyPreviewPath and previewFileUrl follow the legacy extension tables and abs/path query', () => {
  assert.equal(classifyPreviewPath('docs/a.PDF'), 'pdf');
  assert.equal(classifyPreviewPath('docs/report.docx'), 'office');
  assert.equal(classifyPreviewPath('/abs/report.docx'), 'download');
  assert.equal(classifyPreviewPath('site/index.html'), 'isolated');
  assert.equal(classifyPreviewPath('nb/run.ipynb'), 'isolated');
  assert.equal(classifyPreviewPath('/tmp/page.html'), 'text');
  assert.equal(classifyPreviewPath('img/x.webp'), 'image');
  assert.equal(classifyPreviewPath('notes.md'), 'text');
  assert.equal(classifyPreviewPath('book.epub'), 'text');
  assert.equal(classifyPreviewPath('archive.zip'), 'download');
  assert.equal(previewFileUrl('docs/a b.pdf'), '/api/file?path=docs%2Fa%20b.pdf');
  assert.equal(previewFileUrl('/tmp/x/a.pdf'), '/api/file?abs=%2Ftmp%2Fx%2Fa.pdf');
});

test('createDocumentSource keeps PDF bytes as a parsed document (never empty text) and loads pdf.js lazily', async () => {
  const fake = makeFakePdf({ numPages: 2 });
  const imports = [];
  const pdfLibrary = createPdfLibraryLoader({ importModule: async (url) => { imports.push(url); return fake.mod; } });
  const pdfBytes = new TextEncoder().encode('%PDF-1.7 fake body');
  const fetched = [];
  const source = createDocumentSource({
    api: createApiClient({ fetchImpl: async () => jsonResponse({}) }),
    pdfLibrary,
    fetch: async (url, init) => {
      fetched.push({ url, init });
      return bytesResponse(pdfBytes, { 'X-Doc-Ver': 'v1', 'X-Doc-Meta': 'm1' });
    },
  });
  assert.deepEqual(imports, [], 'pdf.js must not load before a PDF opens');
  const prepared = await source.load('docs/a.pdf', { transactional: true });
  assert.equal(prepared.kind, 'pdf');
  assert.equal(prepared.text, '');
  assert.equal(prepared.doc, fake.pdfDoc);
  assert.deepEqual(prepared.geometry, [{ width: 600, height: 800 }, { width: 600, height: 800 }]);
  assert.equal(prepared.ver, 'v1');
  assert.equal(prepared.meta, 'm1');
  assert.deepEqual(imports, ['/static/vendor/dist/pdf.mjs']);
  assert.equal(fake.mod.GlobalWorkerOptions.workerSrc, '/static/vendor/dist/pdf.worker.mjs');
  assert.equal(fake.getDocumentCalls.length, 1);
  assert.equal(fake.getDocumentCalls[0].isEvalSupported, false);
  assert.ok(fake.getDocumentCalls[0].data instanceof Uint8Array);
  assert.equal(new TextDecoder().decode(fake.getDocumentCalls[0].data), '%PDF-1.7 fake body');
  assert.equal(fetched[0].url, '/api/file?path=docs%2Fa.pdf');
  assert.equal(fetched[0].init.cache, 'no-store');

  const office = await source.load('docs/slides.pptx', {});
  assert.equal(office.kind, 'pdf');
  assert.equal(office.geometry, null, 'non-transactional opens paint progressively');
  assert.equal(fetched.at(-1).url, '/api/file?path=docs%2Fslides.pptx&as=pdf');

  const viewer = await pdfLibrary.loadViewer();
  assert.equal(viewer, fake.mod);
  assert.deepEqual(imports, ['/static/vendor/dist/pdf.mjs', '/static/vendor/dist/pdf_viewer.mjs']);
});

test('createDocumentSource classifies isolated, text, image and download responses and surfaces failures', async () => {
  const posts = [];
  const api = createApiClient({
    fetchImpl: async (url, init) => {
      posts.push({ url, body: JSON.parse(init.body) });
      return jsonResponse({ kind: 'html', url: '/api/raw/tok123/site/index.html', ver: 'v2', meta: 'm2' });
    },
  });
  const responses = new Map([
    ['/api/file?path=site%2Findex.html', () => new Response('<html>x</html>', { headers: { 'X-Doc-Meta': 'm2' } })],
    ['/api/file?path=notes.md', () => new Response('# Title', { headers: { 'X-Doc-Ver': 'v3', 'X-Doc-Meta': 'm3' } })],
    ['/api/file?path=gone.txt', () => new Response('nope', { status: 404 })],
    ['/api/file?path=cloud.txt', () => new Response('iCloud download failed', { status: 502 })],
    ['/api/file?path=img%2Fa.png', () => new Response(new Uint8Array([1, 2, 3]), { headers: { 'Content-Type': 'image/png' } })],
  ]);
  const source = createDocumentSource({ api, fetch: async (url) => responses.get(url)() });

  const frame = await source.load('site/index.html');
  assert.equal(frame.kind, 'frame');
  assert.equal(frame.url, '/api/raw/tok123/site/index.html');
  assert.equal(frame.text, '<html>x</html>');
  assert.equal(frame.ver, 'v2');
  assert.deepEqual(posts, [{ url: '/api/view', body: { path: 'site/index.html' } }]);

  const md = await source.load('notes.md');
  assert.deepEqual([md.kind, md.text, md.markdown, md.ver, md.meta], ['text', '# Title', true, 'v3', 'm3']);

  const image = await source.load('img/a.png');
  assert.equal(image.kind, 'image');
  assert.match(image.url, /^blob:/);
  image.dispose();

  await assert.rejects(source.load('gone.txt'), /无法读取文件/);
  await assert.rejects(source.load('cloud.txt'), /iCloud download failed/);
  const download = await source.load('archive.zip');
  assert.deepEqual([download.kind, download.url], ['download', '/api/file?path=archive.zip']);
  await assert.rejects(source.load('archive.zip', { transactional: true }), /不支持预览/);

  const ctl = new AbortController();
  ctl.abort(new DOMException('stop', 'AbortError'));
  await assert.rejects(source.load('notes.md', { signal: ctl.signal }), { name: 'AbortError' });
});

test('isolated view rejects a /api/view answer that is not a /api/raw token URL', async () => {
  const api = createApiClient({ fetchImpl: async () => jsonResponse({ kind: 'html', url: 'https://evil.example/' }) });
  const source = createDocumentSource({ api, fetch: async () => new Response('x') });
  await assert.rejects(source.load('a.html'), /无法打开隔离原页/);
  const failing = createDocumentSource({
    api: createApiClient({ fetchImpl: async () => jsonResponse({ error: 'convert', detail: 'nbconvert failed' }, 502) }),
    fetch: async () => new Response('x'),
  });
  await assert.rejects(failing.load('nb.ipynb'), /nbconvert failed/);
});

test('mathClose matches pandoc rules: currency rejected, $\\pm$ before digits accepted', () => {
  const currency = 'cost $5 million to $10 million';
  assert.equal(mathClose(currency, currency.indexOf('$')), -1);
  const pm = '97.64$\\pm$0.08';
  assert.equal(mathClose(pm, pm.indexOf('$')), pm.lastIndexOf('$'));
  assert.equal(mathClose('$ x$', 0), -1);
  assert.equal(mathClose('$E=mc^2$.', 0), 7);
});

test('md-dom parity: escaped underscores, intraword underscores, inline math and KaTeX fallback', () => {
  const { render, katex } = makeMd();
  const host = render('Use cus\\_plain and C_0 and hm_n1.0 with $E=mc^2$ and $\\bad{x}$.');
  const p = byTag(host, 'p')[0];
  assert.equal(byTag(host, 'em').length, 0);
  assert.match(p.textContent, /^Use cus_plain and C_0 and hm_n1\.0 with E=mc\^2 and \$\\bad\{x\}\$\.$/);
  assert.equal(byClass(host, 'katex').length, 1);
  assert.equal(byClass(host, 'tp-math-err').length, 1);
  assert.deepEqual(katex.calls[0].opts.macros, { '\\textsc': '\\text{#1}', '\\mbox': '\\text{#1}' });
  assert.equal(katex.calls[0].opts.throwOnError, true);
});

test('md-dom with the real vendored markdown-it and KaTeX builds .katex DOM, macros, display math and error fallback', () => {
  const doc = createFakeDocument();
  doc.compatMode = 'CSS1Compat';
  const ctx = vm.createContext({ console, URL, atob, btoa, TextDecoder, TextEncoder, document: doc });
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.runInContext(fs.readFileSync(path.join(VENDOR_DIST, 'markdown-it.min.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(VENDOR_DIST, 'katex.min.js'), 'utf8'), ctx);
  const md = createMarkdownDom({ markdownIt: ctx.markdownit, katex: ctx.katex, document: doc, IntersectionObserver: null });
  const host = doc.createElement('div');
  host.appendChild(md.toNodes('Inline $E = mc^2$, $\\textsc{Proc}$ and $\\frac{1}{0$.\n\n$$\n\\sum_i x_i\n$$\n\n<iframe srcdoc="<script>x()</script>"></iframe>', { doc: true }));
  assert.equal(byClass(host, 'katex').length, 3);
  assert.equal(byClass(host, 'katex-display').length, 1);
  assert.equal(byClass(host, 'tp-math-err').length, 1);
  assert.match(byClass(host, 'tp-math-err')[0].textContent, /^\$\\frac\{1\}\{0\$$/);
  assert.equal(byTag(host, 'iframe').length, 0);
  for (const node of findAll(host, () => true)) assert.equal(node.innerHTMLWrites ?? 0, 0);
});

test('md-dom + composePage: external equation numbers never duplicate or swallow trailing paragraphs', () => {
  const doc = createFakeDocument();
  doc.compatMode = 'CSS1Compat';
  const ctx = vm.createContext({ console, URL, atob, btoa, TextDecoder, TextEncoder, document: doc });
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.runInContext(fs.readFileSync(path.join(VENDOR_DIST, 'markdown-it.min.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(VENDOR_DIST, 'katex.min.js'), 'utf8'), ctx);
  const md = createMarkdownDom({ markdownIt: ctx.markdownit, katex: ctx.katex, document: doc, IntersectionObserver: null });

  const leadEn = 'To overcome the first obstacle, we permute the rows and columns of every circulant before adding them, and Eq. 5 becomes';
  const eqEn = '$$P \\operatorname{Circ}(g) Q^{\\top} = (P F_n) \\operatorname{diag}(\\lambda(g)) (Q F_n)^*.$$ (7)';
  const tailEn = 'The matrices $P F_n$ and $Q F_n$ are still unitary, generated from the same $n$ values (see Eq. (7) and cost $5 to $10).';
  const en = ['@@B', leadEn, '@@B', eqEn, '@@B', tailEn].join('\n');
  const zh = [
    '@@1',
    '为了克服第一个障碍，我们对每个循环矩阵的行和列进行置换，式 5 变为',
    '',
    eqEn,
    '',
    '矩阵 $P F_n$ 和 $Q F_n$ 仍然是酉矩阵，由相同的 $n$ 个值生成（见式 (7)，花费 $5 到 $10）。',
  ].join('\n');
  const u = { kind: 'page', page: 5, text: '', en, zh, cut: null, refplan: [] };
  const composed = composePage([u], u, { en, zh });
  assert.equal(composed.status, 'ok');
  assert.equal(composed.merged.length, 1);
  for (const text of [composed.merged[0].md, composed.merged[0].en]) {
    assert.equal((text.match(/\\tag\{7\}|\(7\)/g) || []).length, 2, 'one equation tag plus one prose Eq. (7) reference');
    assert.doesNotMatch(text, /\(7\)\s*\(7\)/);
    const host = doc.createElement('div');
    host.appendChild(md.toNodes(text));
    assert.equal(byClass(host, 'tp-math-err').length, 0);
    assert.equal(byClass(host, 'katex-display').length, 1);
    assert.equal(byClass(host, 'katex').length, 4, '1 display + 3 inline formulas');
    assert.equal(byTag(host, 'p').length, 2, 'lead and trailing paragraphs stay separate');
  }

  // Appendix/letter labels, existing \tag / \quad (n) avoid double-tagging, non-label suffix stays prose,
  // and inline $y$ inside \text{...} inside display math renders cleanly.
  const variants = [
    '$$a = b$$ (A.7)\n\nNext $x$.',
    '$$a = b$$ (2.3a)\n\nNext $x$.',
    '$$a = b \\tag{7}$$ (7)\n\nNext $x$.',
    '$$a = b \\quad (7)$$ (7)\n\nNext $x$.',
    '$$\\text{CE}(p) = -\\log p_y \\quad \\text{(for $y$).} \\quad (1)$$\n\nNext $x$.',
    '$$a = b$$ trailing prose with $x$.',
  ];
  for (const sample of variants) {
    const host = doc.createElement('div');
    host.appendChild(md.toNodes(sample));
    assert.equal(byClass(host, 'tp-math-err').length, 0, sample);
    assert.equal(byClass(host, 'katex-display').length, 1, sample);
    assert.equal(byTag(host, 'p').length, 1, sample);
  }
  assert.equal(normalizeMath('$$a = b$$ (7)'), '$$a = b\n\\tag{7}$$');
  assert.equal(normalizeMath('$$a = b \\tag{7}$$ (7)'), '$$a = b \\tag{7}$$');
  assert.equal(normalizeMath('```\n$$not math$$ (7)\n```'), '```\n$$not math$$ (7)\n```');

  // Truly unclosed display math must not cross a blank line or synthesize a trailing $$, while prose below renders.
  const unclosed = '$$a + b = c\n\nFollowing paragraph with $P F_n$ and \\$5.';
  const hostUnclosed = doc.createElement('div');
  hostUnclosed.appendChild(md.toNodes(unclosed));
  const errs = byClass(hostUnclosed, 'tp-math-err');
  assert.equal(errs.length, 1);
  assert.equal(errs[0].textContent, '$$a + b = c', 'fallback shows raw slice without fabricating a closing $$');
  assert.equal(byTag(hostUnclosed, 'p').length, 1);
  assert.equal(byClass(hostUnclosed, 'katex').length, 1, 'inline math in the next paragraph still renders');
  assert.equal(inspectMath(unclosed).error, 'unclosed_math');
  assert.equal(inspectMath('$$a = b$$ (7) (7)').error, 'duplicate_math_label');
  assert.equal(mathStructureError('Let $x \\in \\mathbb{C}^n$.', '设 $x \\in \\C^n$。'), 'math_command');
});

test('md-dom tables: math pipes stay in one cell, extra body column is kept, numeric columns align right', () => {
  const { render } = makeMd();
  const host = render([
    '| early $\\|g\\|$ (bind) | late |',
    '|---|---|',
    '| 1 | 2 |',
  ].join('\n'));
  const ths = byTag(host, 'th');
  assert.equal(ths.length, 2);
  assert.equal(byClass(ths[0], 'katex')[0].textContent, '\\|g\\|');
  assert.equal(byClass(host, 'tp-tablewrap').length, 1);

  const wide = render([
    '| Method | Up | Down |',
    '|---|---|---|',
    '| Bounded | A | 0.772 | 2 |',
    '| | B | 1.340 | 4 |',
    '| | C | 1.5 | 6 |',
  ].join('\n'));
  const heads = byTag(wide, 'th');
  assert.equal(heads.length, 4);
  assert.equal(heads[0].textContent, '');
  assert.equal(heads[1].textContent, 'Method');
  for (const tr of byTag(byTag(wide, 'tbody')[0], 'tr')) assert.equal(byTag(tr, 'td').length, 4);
  const firstRow = byTag(byTag(wide, 'tbody')[0], 'tr')[0];
  assert.equal(byTag(firstRow, 'td')[2].className, 'tp-num');
  assert.equal(byTag(firstRow, 'td')[1].className, '');
});

test('md-dom tables: spanning cells, rules, dashes and a first group without a label', () => {
  const { render } = makeMd();
  const table = (md) => {
    const host = render(md);
    const rows = byTag(byTag(host, 'tbody')[0], 'tr');
    return { rows, cells: (i) => byTag(rows[i], 'td').map((td) => [td.textContent, Number(td.getAttribute('colspan') || 1), td.className]), groups: rows.map((tr) => tr.className === 'tp-grp') };
  };
  const body = [
    '| 速度 | 车型 | $n$ | 质量 | 能耗 |',
    '|---|---|---|---|---|',
    '| | 基准 | --- | 11.2 | 3.3 |',
    '| 80% | **甲** | 8 | $\\mathbf{0.3}$ | 2.1 |',
    '| | 乙 | 32 | 1.1 | 1.0 |',
    '| 90% | \\textbf{甲} | 16 | 0.6 | 3.3 |',
    '| | 乙 | \\multicolumn{3}{c}{未达到} |',
  ];
  const t = table(body.join('\n'));
  assert.deepEqual(t.cells(0)[2], ['\u2014', 1, 'tp-num']);
  assert.deepEqual(t.cells(4), [['', 1, 'tp-num'], ['乙', 1, ''], ['未达到', 3, 'tp-c']]);
  assert.equal(byTag(t.rows[3], 'strong')[0].textContent, '甲');
  assert.deepEqual(t.groups, [false, true, false, true, false], 'a blank first label still separates groups');

  // Printed rules win over guessing, and empty cells under a spanning cell are not extra columns.
  const ruled = table([...body.slice(0, 3), '| \\midrule |', ...body.slice(3, 6), '| \\hline 95% | 乙 | \\multicolumn{3}{c}{未达到} | | |', '| \\bottomrule |'].join('\n'));
  assert.deepEqual(ruled.groups, [false, true, false, false, true]);
  assert.deepEqual(ruled.cells(4), [['95%', 1, 'tp-num'], ['乙', 1, ''], ['未达到', 3, 'tp-c']]);

  // Code and math that merely mention these commands are left alone.
  assert.deepEqual(table('| a | b |\n|---|---|\n| `\\multicolumn{2}{c}{x}` | `---` |').cells(0).map(([x, n]) => [x, n]), [['\\multicolumn{2}{c}{x}', 1], ['---', 1]]);

  assert.equal(plainTables(['| 乙 | \\multicolumn{3}{c}{未达到} | | |', '| \\midrule |', '| a | b |'].join('\n')), '| 乙 | 未达到 |  |  |\n| a | b |');
});

test('emphasis closes next to Chinese text and punctuation, and LaTeX styles in cells become Markdown', () => {
  const { render } = makeMd();
  const marked = (md) => { const host = render(md); return [host.textContent, ...['strong', 'em', 'code'].map((tag) => byTag(host, tag).map((n) => n.textContent).join('/'))]; };
  assert.deepEqual(marked('这是**重点：**后面的字'), ['这是重点：后面的字', '重点：', '', '']);
  assert.deepEqual(marked('**假设 1.**设其有界，所谓*“可分”*的情形'), ['假设 1.设其有界，所谓“可分”的情形', '假设 1.', '“可分”', '']);
  assert.deepEqual(marked('**收敛。***证明*如下，用`fft`计算'), ['收敛。证明如下，用fft计算', '收敛。', '证明', 'fft']);
  assert.deepEqual(marked('***粗斜体。***后文'), ['粗斜体。后文', '粗斜体。', '粗斜体。', '']);
  assert.deepEqual(marked('面积 3 * 4 * 5，乘号 * 不变'), ['面积 3 * 4 * 5，乘号 * 不变', '', '', '']);
  assert.deepEqual(marked('English **bold.**Next stays as CommonMark has it'), ['English **bold.**Next stays as CommonMark has it', '', '', '']);
  const cells = byTag(render('| a | b | c |\n|---|---|---|\n| \\textbf{\\textit{甲}} | \\texttt{x_y} | \\textsc{Abc} \\emph{乙} |'), 'td');
  assert.deepEqual(cells.map((td) => td.textContent), ['甲', 'x_y', 'Abc 乙']);
  assert.deepEqual(['strong', 'em'].map((tag) => byTag(cells[0], tag).length), [1, 1]);
  assert.deepEqual([byTag(cells[1], 'code').length, byTag(cells[2], 'em')[0].textContent], [1, '乙']);
});

test('md-dom [[FIGURE]] captions, CONT markers and algorithm fences', () => {
  const { render } = makeMd();
  const fig = render('[[FIGURE]]\nFigure 3: The **caption** text\n\nNext paragraph.');
  const caps = byClass(fig, 'tp-figcap');
  assert.equal(caps.length, 1);
  assert.equal(caps[0].textContent, 'Figure 3: The caption text');
  assert.equal(byTag(caps[0], 'strong').length, 1);
  const translated = render('[[图]] 图 2：标题');
  assert.equal(byClass(translated, 'tp-figcap')[0].textContent, '图 2：标题');
  const cont = render('[[PAGE-CONT]] continued sentence');
  assert.equal(byClass(cont, 'tp-figcap').length, 0);

  const algo = render(['```algorithm', '1: Init $x$', '2:   for i do', '10:  step', '3: end', '```'].join('\n'));
  const box = byClass(algo, 'tp-algo')[0];
  const rows = byClass(box, 'tp-algo-l');
  assert.equal(rows.length, 4);
  assert.deepEqual(byClass(box, 'tp-algo-n').map((n) => n.textContent), ['1:', '2:', '10:', '3:']);
  const bodies = byClass(box, 'tp-algo-c');
  assert.equal(bodies[0].style.paddingLeft, undefined);
  assert.equal(bodies[1].style.paddingLeft, '1em');
  assert.equal(bodies[2].style.paddingLeft, '1em');
  assert.equal(byClass(bodies[0], 'katex').length, 1);
  assert.equal(byTag(algo, 'pre').length, 0);

  const code = render('```sh\nif [ "$a" = "$b" ]; then echo $HOME; fi\n```');
  const codeEl = byTag(code, 'code')[0];
  assert.equal(codeEl.textContent, 'if [ "$a" = "$b" ]; then echo $HOME; fi');
  assert.equal(codeEl.className, 'language-sh');
  assert.equal(byClass(code, 'katex').length, 0);
});

test('md-dom XSS negative controls: raw HTML is inert text, javascript: links are not links', () => {
  const { render } = makeMd();
  const host = render('<script>window.x=1</script> <img src=x onerror=alert(1)>\n\n[bad](javascript:alert(1)) [ok](https://example.org/a)');
  assert.equal(byTag(host, 'script').length, 0);
  assert.equal(byTag(host, 'img').length, 0);
  assert.match(host.textContent, /<script>window\.x=1<\/script>/);
  const links = byTag(host, 'a');
  assert.equal(links.length, 1);
  assert.equal(links[0].getAttribute('href'), 'https://example.org/a');
  assert.equal(links[0].getAttribute('rel'), 'noopener noreferrer');
  assert.equal(links[0].getAttribute('target'), '_blank');
  assert.match(host.textContent, /\[bad\]\(javascript:alert\(1\)\)/);
  for (const node of findAll(host, () => true)) assert.equal(node.innerHTMLWrites ?? 0, 0);
});

test('md-dom resolves only local file links and preserves literal code around soft wraps', () => {
  const document = createFakeDocument();
  const md = createMarkdownDom({ document, markdownIt: loadRealMarkdownIt() });
  const uri = 'file:///tmp/My%20Paper.tex#L759-L765';
  for (const doc of [false, true]) {
    const opened = [];
    const frag = md.toNodes(`[paper.tex:759-765](${uri})\n[**wrapped**]\n(file://localhost/tmp/a.tex#L3)`, {
      doc, href: (href) => () => opened.push(href),
    });
    const links = byTag(frag, 'a');
    assert.equal(links.length, 2);
    assert.equal(links[0].textContent, 'paper.tex:759-765');
    assert.equal(links[0].getAttribute('title'), '/tmp/My Paper.tex');
    assert.equal(links[0].className, 'mdlink mdfile');
    assert.ok(links.every((link) => !link.hasAttribute('href')));
    links[0].click();
    links[1].dispatch('keydown', { key: 'Enter' });
    assert.deepEqual(opened, [uri, 'file://localhost/tmp/a.tex#L3']);
    assert.equal(byTag(links[1], 'strong')[0].textContent, 'wrapped');
  }
  const plain = md.toNodes(`[paper](${uri})`);
  const ref = byClass(plain, 'mdfile-ref')[0];
  assert.equal(ref.textContent, 'paper');
  assert.equal(ref.getAttribute('title'), '/tmp/My Paper.tex');
  const unsafe = ['file://example.net/a', 'file:/tmp/a', 'file:////server/file', 'file://localhost//server/file',
    'file:///tmp/a%00', 'file:///tmp/a&#10;b', 'file:///tmp/a\0b', 'javascript:alert(1)', 'vbscript:foo', 'data:image/png;base64,a'];
  const source = unsafe.map((href) => `[bad](${href})`).join('\n\n');
  assert.equal(byClass(md.toNodes(source), 'mdfile-ref').length, 0);
  assert.equal(byTag(md.toNodes(source), 'a').length, 0);
  const literal = '[x]\n(file:///tmp/a)';
  const code = md.toNodes('```text\n' + literal + '\n```');
  assert.equal(byTag(code, 'code')[0].textContent, literal);
  assert.equal(byTag(code, 'a').length, 0);
});

test('Explainer file range opens in Workspace Preview at its first source line', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  win.markdownit = loadRealMarkdownIt();
  for (const id of ['workspace-root', 'ws-main', 'files-pane', 'preview-pane', 'explainer-panel', 'explainer-mount']) doc.register(id);
  const offsets = [], requests = [];
  doc.createRange = () => ({ setStart(_node, off) { offsets.push(off); }, setEnd() {}, getBoundingClientRect: () => ({ top: 100 }) });
  const text = 'first line\nsecond line\nthird line\nfourth line';
  const href = 'file:///tmp/My%20Paper.tex#L3-L4';
  const fetchImpl = async (path, req) => {
    requests.push({ path, body: req?.body ? JSON.parse(req.body) : null });
    if (path === '/api/term/file') return jsonResponse({ abs: '/tmp/My Paper.tex', name: 'My Paper.tex', line: 3, end_line: 4 });
    if (path.startsWith('/api/file?abs=')) return new Response(text);
    if (path === '/api/preview/open') return jsonResponse({ ok: true, rev: 1, items: [], last_active_id: null });
    if (path === '/api/read') return jsonResponse({ ok: true, t: 1 });
    if (path.startsWith('/api/explain/session')) return jsonResponse({ events: [{ id: 'a', role: 'assistant', text: `[paper:3-4](${href})` }], total: 1 });
    return jsonResponse({ ok: true });
  };
  win.fetch = fetchImpl;
  const shell = await createWorkspaceShell({ document: doc, window: win, api: createApiClient({ fetchImpl }),
    capabilities: { bundles: ['explainer'] }, renderers: {}, watchFactory: createFakeEventSource,
    socketFactory: () => ({ close() {}, send() {} }) });
  t.after(() => shell.dispose());
  const ex = shell.mountedViews.get('explainer');
  assert.ok(ex);
  await ex.setVisible(true);
  const preview = doc.querySelector('[data-role="preview-source"]');
  assert.ok(preview);
  preview.clientHeight = 40;
  preview.scrollHeight = 150;
  Object.defineProperty(preview, 'textContent', {
    get() { return this.firstChild?.data ?? ''; },
    set(value) { this.replaceChildren(doc.createTextNode(value)); },
  });
  const link = ex.view.elements.stream.querySelector('.mdfile');
  assert.ok(link);
  assert.equal(link.hasAttribute('href'), false);
  link.click();
  await tick();
  assert.deepEqual(requests.find(({ path }) => path === '/api/term/file')?.body, { uri: href });
  assert.equal(preview.textContent, text);
  assert.equal(offsets.at(-1), text.indexOf('third line'));
});

test('md-dom document mode rebuilds allowlisted HTML only: drops script, strips events and unsafe hrefs', () => {
  const parsed = [];
  const html = '<p><a href="javascript:alert(1)" onclick="steal()">bad</a><script>evil()</script><b title="t">bold</b></p>';
  class FakeParser {
    parseFromString(markup, type) {
      parsed.push([markup, type]);
      const tree = inertEl('p', {}, [
        inertEl('a', { href: 'javascript:alert(1)', onclick: 'steal()' }, [inertText('bad')]),
        inertEl('script', {}, [inertText('evil()')]),
        inertEl('b', { title: 't' }, [inertText('bold')]),
      ]);
      return { body: inertEl('body', {}, [tree]) };
    }
  }
  const { render } = makeMd({ DOMParser: FakeParser });
  const opened = [];
  const host = render(`${html}\n\n[rel](sub/other.md) [ext](ftp://x/y)`, createMarkdownHooks('docs/readme.md', {
    onOpen: (p, name) => opened.push([p, name]),
  }));
  assert.equal(byTag(host, 'script').length, 0);
  assert.doesNotMatch(host.textContent, /evil/);
  const anchors = byTag(host, 'a');
  const bad = anchors.find((a) => a.textContent === 'bad');
  assert.equal(bad.getAttribute('href'), null);
  assert.equal(bad.getAttribute('onclick'), null);
  assert.equal(byTag(host, 'b')[0].getAttribute('title'), 't');
  assert.ok(parsed.some(([, type]) => type === 'text/html'));
  const relLink = anchors.find((a) => a.textContent === 'rel');
  assert.equal(relLink.className, 'mdlink');
  relLink.dispatch('click');
  assert.deepEqual(opened, [['docs/sub/other.md', 'other.md']]);
  assert.equal(anchors.find((a) => a.textContent === 'ext').getAttribute('href'), null);
});

test('md-dom loads Mermaid lazily only when a mermaid fence is present and inserts sanitized SVG nodes', async () => {
  const loads = [];
  const svgInputs = [];
  const fakeMermaid = {
    initialized: null,
    initialize(opts) { fakeMermaid.initialized = opts; },
    async render() {
      return { svg: '<svg viewBox="0 0 10 10"><script>alert(1)</script><rect width="1" height="1" onclick="x()"/></svg>' };
    },
  };
  class FakeParser {
    parseFromString(markup, type) {
      svgInputs.push([markup, type]);
      const root = inertEl('svg', { viewBox: '0 0 10 10' }, [inertEl('rect', { width: '1', onclick: 'x()' })]);
      return { documentElement: root, querySelector: () => null };
    }
  }
  const renderMermaid = createLazyMermaidRenderer({
    document: null,
    loadScript: async (url, opts) => { loads.push([url, opts.globalName]); return fakeMermaid; },
  });
  const { render, md } = makeMd({ DOMParser: FakeParser, renderMermaid });
  render('# No diagrams here\n\n```js\nconst a = 1;\n```');
  await tick();
  assert.equal(loads.length, 0);

  const host = render('```mermaid\ngraph TD; A-->B\n```');
  const wrap = byClass(host, 'tp-mermaid')[0];
  assert.equal(wrap.dataset.mermaid, 'graph TD; A-->B');
  await md.renderDiagrams(host);
  await tick();
  assert.deepEqual(loads, [['/static/vendor/dist/mermaid.min.js', 'mermaid']]);
  assert.equal(fakeMermaid.initialized.securityLevel, 'strict');
  assert.equal(fakeMermaid.initialized.theme, 'dark');
  assert.equal(wrap.dataset.mmdState, 'done');
  assert.doesNotMatch(svgInputs[0][0], /<script|onclick/i);
  const rect = byTag(wrap, 'rect')[0];
  assert.equal(rect.getAttribute('onclick'), null);
  assert.equal(byTag(wrap, 'summary')[0].textContent, '源码');
});

test('md-dom parses repeated Mermaid source once and mounts independent deep clones', async () => {
  const doc = createFakeDocument();
  const createElementNS = doc.createElementNS;
  let clones = 0;
  doc.createElementNS = (ns, tag) => {
    const el = createElementNS(ns, tag);
    el.cloneNode = (deep) => {
      clones++;
      const copy = doc.createElementNS(ns, tag);
      for (const { name, value } of el.attributes) copy.setAttribute(name, value);
      if (deep) for (const child of el.childNodes) copy.appendChild(child.cloneNode(true));
      return copy;
    };
    return el;
  };
  const parses = [];
  class Parser {
    parseFromString(markup, type) {
      parses.push([markup, type]);
      return { documentElement: inertEl('svg', {}, [inertEl('rect', { width: '10' })]) };
    }
  }
  const svg = '<svg><rect width="10"/></svg>';
  let renders = 0;
  const md = createMarkdownDom({ document: doc, markdownIt: loadRealMarkdownIt(), DOMParser: Parser,
    IntersectionObserver: null, renderMermaid: async () => { renders++; return svg; } });
  const diagram = '```mermaid\ngraph TD; A-->B\n```';
  const root = doc.createElement('div');
  root.appendChild(md.toNodes(`${diagram}\n\n${diagram}`));
  await md.renderDiagrams(root);
  const [first, second] = byTag(root, 'svg');
  assert.ok(first && second);
  assert.notEqual(first, second);
  assert.equal(byTag(second, 'rect')[0].getAttribute('width'), '10');
  byTag(first, 'rect')[0].setAttribute('width', '99');

  root.appendChild(md.toNodes(diagram));
  await md.renderDiagrams(root);
  const third = byTag(root, 'svg')[2];
  assert.notEqual(second, third);
  assert.equal(byTag(third, 'rect')[0].getAttribute('width'), '10', 'cache is independent of mounted diagrams');
  assert.equal(renders, 1);
  assert.deepEqual(parses, [[svg, 'image/svg+xml']]);
  assert.equal(clones, 6, 'deep clone for the template and for both hits');
});

test('pdf page window mounts vector images only near visible pages and releases them when idle', async () => {
  const timers = createFakeTimers().install();
  try {
    const doc = createFakeDocument();
    const win = createFakeWindow({ document: doc });
    win.IntersectionObserver = FakeIntersectionObserver;
    const fake = makeFakePdf({ numPages: 10 });
    const scrollBox = doc.createElement('div');
    doc.body.appendChild(scrollBox);
    const view = createPdfPageView({
      document: doc, window: win, pdfLibrary: { loadViewer: async () => ({}) }, scrollBox,
      rel: 'docs/a.pdf', pdfDoc: fake.pdfDoc, geometry: fake.geometry, ver: 'v1',
    });
    assert.equal(view.pageElements().length, 10, 'pages are built detached before mount');
    assert.ok(view.container.parentNode === null);
    view.mount(scrollBox);
    const imgs = () => view.pageElements().map((pg) => pg.querySelector('.pdfpage'));
    assert.equal(imgs()[0].dataset.src, pageSvgUrl('docs/a.pdf', 1, 'fp1', 'v1'));
    assert.equal(imgs()[0].dataset.src, '/api/pagesvg?path=docs%2Fa.pdf&page=1&v=fp1&ver=v1');
    assert.equal(pageSvgUrl('/abs/x.pdf', 2, 'fp', ''), '/api/pagesvg?abs=%2Fabs%2Fx.pdf&page=2&v=fp');
    assert.equal(imgs().filter((i) => i.getAttribute('src')).length, 0);
    assert.equal(view.pageElements()[0].style.width, '600px');

    const io = FakeIntersectionObserver.last;
    const pg = (n) => view.pageElement(n);
    io.fire([[pg(5), true]]);
    assert.deepEqual(imgs().map((i, k) => (i.getAttribute('src') ? k + 1 : null)).filter(Boolean), [4, 5, 6]);
    io.fire([[pg(5), false], [pg(9), true]]);
    assert.deepEqual(imgs().map((i, k) => (i.getAttribute('src') ? k + 1 : null)).filter(Boolean), [6, 8, 9, 10]);
    io.fire([[pg(9), false]]);
    timers.advance(19999);
    assert.ok(imgs().some((i) => i.getAttribute('src')));
    timers.advance(1);
    assert.equal(imgs().filter((i) => i.getAttribute('src')).length, 0);

    io.fire([[pg(2), true]]);
    view.suspend();
    assert.equal(imgs().filter((i) => i.getAttribute('src')).length, 0);
    view.resume();
    assert.deepEqual(imgs().map((i, k) => (i.getAttribute('src') ? k + 1 : null)).filter(Boolean), [1, 2, 3]);

    view.dispose();
    assert.equal(fake.pdfDoc.destroyed, 1);
    assert.equal(doc.listenerCount(), 0);
    assert.equal(io.targets.size, 0);
  } finally {
    timers.uninstall();
  }
});

test('pdf stale page falls back after a 409 and marks the document stale once', async () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  win.IntersectionObserver = FakeIntersectionObserver;
  win.URL = { createObjectURL: () => 'blob:page', revokeObjectURL() {} };
  const fake = makeFakePdf({ numPages: 1 });
  fake.pdfDoc.getPage = async () => ({
    getViewport: ({ scale }) => ({ width: 600 * scale, height: 800 * scale }),
    render: () => ({ promise: Promise.resolve() }),
  });
  const origCreate = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const node = origCreate(tag);
    if (tag === 'canvas') {
      node.getContext = () => ({ fillRect() {} });
      node.toBlob = (cb) => cb(new Blob(['png']));
    }
    return node;
  };
  let staleCalls = 0;
  const scrollBox = doc.createElement('div');
  const view = createPdfPageView({
    document: doc, window: win, scrollBox, rel: 'a.pdf', pdfDoc: fake.pdfDoc, geometry: fake.geometry, ver: 'v1',
    fetch: async () => new Response('{"error":"changed"}', { status: 409 }),
    pdfLibrary: { loadViewer: async () => ({}) },
    onStale: () => { staleCalls++; },
  });
  view.mount(scrollBox);
  const img = view.pageElement(1).querySelector('.pdfpage');
  FakeIntersectionObserver.last.fire([[view.pageElement(1), true]]);
  img.dispatch('error');
  for (let i = 0; i < 6; i++) await tick();
  assert.equal(staleCalls, 1);
  assert.equal(view.stale, true);
  assert.equal(img.getAttribute('src'), 'blob:page');
  view.dispose();
});

test('pdf crop requests /api/furniture once, applies the shared box, and reports unusable boxes', async () => {
  assert.equal(furnitureUrl('docs/a b.pdf', 12), '/api/furniture?path=docs%2Fa%20b.pdf&pages=12');
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const fake = makeFakePdf({ numPages: 3 });
  const requests = [];
  const notes = [];
  let box = [0.1, 0.05, 0.8, 0.9];
  const scrollBox = doc.createElement('div');
  const view = createPdfPageView({
    document: doc, window: win, scrollBox, rel: 'docs/a.pdf', pdfDoc: fake.pdfDoc, geometry: fake.geometry,
    pdfLibrary: { loadViewer: async () => ({}) },
    fetch: async (url) => { requests.push(url); return jsonResponse({ box, why: 'ok' }); },
    notify: (msg) => notes.push(msg),
  });
  view.mount(scrollBox);
  assert.equal(await view.toggleCrop(), true);
  assert.deepEqual(requests, ['/api/furniture?path=docs%2Fa.pdf&pages=3']);
  assert.equal(view.cropActive, true);
  const pg = view.pageElement(1);
  const inn = pg.querySelector('.pdfin');
  assert.equal(pg.style.width, '600px');
  assert.equal(inn.style.width, '750px');
  assert.equal(inn.style.left, '-75px');
  assert.equal(parseFloat(inn.style.top), -0.05 * 750 * (800 / 600));
  assert.equal(parseFloat(pg.style.height), 750 * (800 / 600) * 0.9);
  assert.equal(await view.toggleCrop(), true);
  assert.equal(view.cropActive, false);
  assert.equal(inn.style.width, '600px');
  assert.equal(await view.toggleCrop(), true);
  assert.equal(view.cropActive, true);
  assert.equal(requests.length, 1, 'the box is cached per document');
  view.dispose();

  const crop = createCropState();
  box = null;
  assert.equal(await crop.toggle({ fetch: async () => jsonResponse({ box: null, why: 'model_no_body' }), rel: 'x.pdf', pages: 2, notify: (m) => notes.push(m) }), false);
  assert.equal(crop.crop, false);
  assert.match(notes.at(-1), /未能识别本文的正文范围/);
  const full = createCropState();
  assert.equal(await full.toggle({ fetch: async () => jsonResponse({ box: [0, 0, 0.99, 0.99] }), rel: 'x.pdf', pages: 2, notify: (m) => notes.push(m) }), false);
  assert.match(notes.at(-1), /没有可裁剪的空白边距/);
  assert.deepEqual(full.cropBox(), [0, 0, 1, 1]);
});

test('pdf zoom follows the discrete ladder, clamps at both ends, and returns exactly to fit width', () => {
  const doc = createFakeDocument();
  const fake = makeFakePdf({ numPages: 2 });
  const scrollBox = doc.createElement('div');
  const zooms = [];
  const view = createPdfPageView({
    document: doc, window: createFakeWindow({ document: doc }), scrollBox, rel: 'a.pdf', pdfDoc: fake.pdfDoc,
    geometry: fake.geometry, pdfLibrary: { loadViewer: async () => ({}) }, onZoomChange: (z) => zooms.push(z),
  });
  view.mount(scrollBox);
  assert.equal(view.zoomStep(1), true);
  assert.equal(view.pageElement(1).style.width, '750px');
  assert.equal(view.container.classList.contains('nopan'), false);
  view.zoomStep(-1);
  assert.equal(view.pageElement(1).style.width, '600px');
  assert.equal(view.container.classList.contains('nopan'), true);
  for (let i = 0; i < 20; i++) view.zoomStep(1);
  assert.equal(view.zoom, PDF_ZOOM_STEPS.at(-1));
  for (let i = 0; i < 20; i++) view.zoomStep(-1);
  assert.equal(view.zoom, PDF_ZOOM_STEPS[0]);
  assert.equal(view.zoomStep(-1), false);
  assert.deepEqual(zooms.slice(0, 2), [1.25, 1]);
  view.dispose();
});

test('text zoom ladder, Markdown source preference and link resolution match the legacy helpers', () => {
  assert.equal(stepTextZoomIndex(3, 1), 4);
  assert.equal(stepTextZoomIndex(TEXT_ZOOM_STEPS.length - 1, 1), TEXT_ZOOM_STEPS.length - 1);
  assert.equal(stepTextZoomIndex(0, -1), 0);
  const doc = createFakeDocument();
  const pre = doc.createElement('pre');
  const md = doc.createElement('div');
  applyTextZoom({ mdView: md, sourcePre: pre }, 1.15);
  assert.equal(md.style['--tp-base'], '18.4px');
  assert.equal(pre.style['--pv-pre-fs'], '13.8px');
  applyTextZoom({ mdView: md, sourcePre: pre }, 1);
  assert.equal(md.style['--tp-base'], undefined);
  const storage = createFakeWindow().localStorage;
  assert.equal(readMarkdownSourcePreference(storage), false);
  writeMarkdownSourcePreference(storage, true);
  assert.equal(storage.getItem('pv:mdsrc'), '1');
  assert.equal(readMarkdownSourcePreference(storage), true);
  assert.equal(mdResolve('docs/a/readme.md', '../img/x.png?raw=1'), 'docs/img/x.png');
  assert.equal(mdResolve('readme.md', '../../etc/passwd'), null);
  assert.equal(mdResolve('/abs/dir/readme.md', 'b.md'), '/abs/dir/b.md');
  const hooks = createMarkdownHooks('docs/readme.md');
  assert.equal(hooks.img('fig/a.png'), '/api/file?path=docs%2Ffig%2Fa.png');
  assert.equal(hooks.img('http://plain.example/a.png'), null);
  assert.equal(hooks.img('https://ok.example/a.png'), 'https://ok.example/a.png');
  assert.equal(hooks.href('javascript:alert(1)'), null);
});

test('fitSpans resizes paired spans to PDF widths and markFurniture marks text outside the body box', () => {
  const doc = createFakeDocument();
  const layer = doc.createElement('div');
  layer.className = 'textLayer';
  const spans = ['Hello', 'world', 'x'].map((t, i) => {
    const s = doc.createElement('span');
    s.textContent = t;
    s.style.fontSize = '10px';
    s.style.left = `${[50, 50, 1][i]}%`;
    s.style.top = `${[50, 60, 50][i]}%`;
    s.getBoundingClientRect = () => ({ left: i * 10, top: 0, width: 100, height: 10, right: i * 10 + 100, bottom: 10 });
    layer.appendChild(s);
    return s;
  });
  const tc = { items: [{ str: 'Hello', width: 55 }, { str: 'world', width: 400 }, { str: 'x', width: 60 }] };
  assert.equal(fitSpans(layer, tc, 2), 2);
  assert.equal(spans[0].style.fontSize, '11.000px');
  assert.equal(spans[1].style.fontSize, '10px', 'out-of-range factors are left untouched');
  assert.equal(fitSpans(layer, { items: [{ str: 'Other' }, { str: 'world' }, { str: 'x' }] }, 2), 0);

  layer.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1000, height: 1000, right: 1000, bottom: 1000 });
  spans[2].getBoundingClientRect = () => ({ left: 5, top: 495, width: 10, height: 10, right: 15, bottom: 505 });
  assert.equal(markFurniture(layer, [0.1, 0.1, 0.8, 0.8]), 1);
  assert.equal(spans[2].dataset.furn, '1');
  assert.equal(spans[2].style.userSelect, 'none');
  assert.equal(spans[0].dataset.furn, undefined);
});

function makeViewHarness({ loadFileSource, beforeOpen, readingSync, onCommit, markdownDom = null, storage = null, notify = () => {} } = {}) {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  win.IntersectionObserver = FakeIntersectionObserver;
  const api = createApiClient({
    fetchImpl: async (url, init) => {
      if (url === '/api/preview/open' && init?.method === 'POST') {
        const body = JSON.parse(init.body);
        await beforeOpen?.(body);
        const item = { id: `id:${body.rel}`, rel: body.rel, name: body.name, rev: 1 };
        return jsonResponse({ rev: 2, active_rev: 2, last_active_id: item.id, items: [item], item });
      }
      return jsonResponse({ ok: true, states: {} });
    },
  });
  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  const frame = doc.createElement('iframe');
  frame.id = 'preview-frame';
  frame.setAttribute('sandbox', 'allow-scripts');
  previewHost.appendChild(frame);
  doc.body.appendChild(filesHost);
  doc.body.appendChild(previewHost);
  let view;
  const openFiles = createOpenFilesController({ api, onStateChange: (state) => view?.renderOpenStrip(state) });
  const reloader = createPreviewReloadController({ onCommit(artifact, context) {
    view.renderPreviewContent();
    onCommit?.(artifact, context);
  } });
  view = mountFilesPreviewView({
    filesContainer: filesHost,
    previewContainer: previewHost,
    browser: createFileBrowser({ api }),
    openFiles,
    reloader,
    readingSync,
    loadFileSource,
    markdownDom,
    pdfLibrary: { loadViewer: async () => ({}) },
    notify,
    storage,
    document: doc,
    window: win,
    fetch: async () => jsonResponse({}),
  });
  return { doc, win, view, openFiles, reloader, previewHost, frame };
}

function gatedLoader() {
  const gates = new Map();
  const calls = [];
  const loader = (rel, opts) => new Promise((resolve, reject) => {
    calls.push({ rel, ...opts });
    gates.set(rel, { resolve, reject, opts });
    opts?.signal?.addEventListener('abort', () => reject(opts.signal.reason), { once: true });
  });
  const waitFor = async (rel) => {
    for (let i = 0; i < 50 && !gates.has(rel); i++) await tick();
    const gate = gates.get(rel);
    gates.delete(rel);
    return gate;
  };
  return { loader, calls, waitFor };
}

test('preview transaction keeps the old document until the new one is prepared; aborted and superseded loads change nothing', async () => {
  const { loader, waitFor } = gatedLoader();
  const disposed = [];
  const text = (rel, body) => ({ kind: 'text', text: body, markdown: false, ver: `v-${rel}`, meta: `m-${rel}`, dispose: () => disposed.push(rel) });
  const { view, reloader } = makeViewHarness({ loadFileSource: loader });

  const pA = view.openAndReloadDocument('a.txt', 'a.txt');
  (await waitFor('a.txt')).resolve(text('a.txt', 'AAA'));
  assert.equal((await pA).status, 'committed');
  assert.equal(view.elements.sourcePre.textContent, 'AAA');
  assert.equal(view.previewMode, 'source');

  const pB = view.openAndReloadDocument('b.txt', 'b.txt');
  const gateB = await waitFor('b.txt');
  assert.equal(view.elements.sourcePre.textContent, 'AAA', 'old DOM stays while the new document prepares');
  assert.equal(view.elements.previewTitle.textContent, 'a.txt');
  reloader.cancel();
  assert.equal((await pB).status, 'aborted');
  assert.equal(gateB.opts.signal.aborted, true);
  assert.equal(view.elements.sourcePre.textContent, 'AAA');
  assert.equal(view.activeDocument.rel, 'a.txt');

  const pC = view.openAndReloadDocument('c.txt', 'c.txt');
  const gateC = await waitFor('c.txt');
  const pD = view.openAndReloadDocument('d.txt', 'd.txt');
  const gateD = await waitFor('d.txt');
  assert.equal(gateC.opts.signal.aborted, true, 'a newer open aborts the pending load');
  gateD.resolve(text('d.txt', 'DDD'));
  assert.equal((await pC).status, 'superseded');
  assert.equal((await pD).status, 'committed');
  assert.equal(view.elements.sourcePre.textContent, 'DDD');
  assert.deepEqual(disposed, ['a.txt'], 'the replaced committed document is released');
  view.dispose();
  assert.deepEqual(disposed, ['a.txt', 'd.txt']);
});

test('mounted preview keeps its incumbent while a later open POST waits', async (t) => {
  const post = Promise.withResolvers(), posted = Promise.withResolvers();
  const staged = Promise.withResolvers(), finishStaging = Promise.withResolvers();
  const released = [], publications = [], reader = [], translated = [];
  const { view, reloader, openFiles } = makeViewHarness({
    async beforeOpen({ rel }) { if (rel === 'c.txt') { posted.resolve(); await post.promise; } },
    async loadFileSource(rel) {
      if (rel === 'b.txt') { staged.resolve(); await finishStaging.promise; }
      return { kind: 'text', text: rel, ver: `v:${rel}`, meta: `m:${rel}`, dispose: () => released.push(rel) };
    },
    readingSync: { flush() {}, loadDocument(rel, { id, ver, meta }) { reader.push([rel, id, ver, meta]); } },
    onCommit(artifact, { previous }) {
      publications.push([artifact.rel, previous?.rel ?? null, view.activeDocument, openFiles.state.currentId,
        view.elements.previewTitle.textContent, view.elements.sourcePre.textContent, translated.at(-1), reader.at(-1)?.[0]]);
    },
  });
  view.setTranslateController({ setDocument: (artifact) => translated.push(artifact?.rel), subscribeState() {}, allowBoth() {}, canTranslate: () => false });
  t.after(() => { view.dispose(); finishStaging.resolve(); post.resolve(); });
  const a = await view.openAndReloadDocument('a.txt');
  const b = view.openAndReloadDocument('b.txt');
  await staged.promise;
  const c = view.openAndReloadDocument('c.txt');
  await posted.promise;
  finishStaging.resolve();
  assert.equal((await b).status, 'superseded');
  assert.equal(reloader.active, a.value);
  assert.equal(view.activeDocument, a.value);
  assert.equal(openFiles.state.currentId, 'id:a.txt');
  assert.equal(view.elements.previewTitle.textContent, 'a.txt');
  assert.equal(view.elements.sourcePre.textContent, 'a.txt');
  assert.deepEqual(translated, [undefined, 'a.txt']);
  assert.deepEqual(reader, [['a.txt', 'id:a.txt', 'v:a.txt', 'm:a.txt']]);
  assert.deepEqual(released, ['b.txt']);
  post.resolve();
  const committed = await c;
  assert.equal(committed.status, 'committed');
  assert.equal(view.elements.sourcePre.textContent, 'c.txt');
  assert.deepEqual(released, ['b.txt', 'a.txt']);
  assert.deepEqual(publications, [
    ['a.txt', null, a.value, 'id:a.txt', 'a.txt', 'a.txt', 'a.txt', 'a.txt'],
    ['c.txt', 'a.txt', committed.value, 'id:c.txt', 'c.txt', 'c.txt', 'c.txt', 'c.txt'],
  ]);
});

test('failed opens show a visible error; failed reloads keep the document and report the cause', async () => {
  const { loader, waitFor, calls } = gatedLoader();
  const notes = [];
  const { view } = makeViewHarness({ loadFileSource: loader, notify: (m) => notes.push(m) });
  const pE = view.openAndReloadDocument('e.txt');
  (await waitFor('e.txt')).reject(new Error('Cannot read the file (it may have been deleted or moved).'));
  assert.equal((await pE).status, 'failed');
  const err = view.elements.renderedPane.querySelector('.pv-error');
  assert.ok(err);
  assert.equal(err.getAttribute('role'), 'alert');
  assert.match(err.textContent, /deleted or moved/);
  assert.equal(view.elements.renderedPane.hidden, false);
  assert.equal(view.elements.previewTitle.textContent, 'e.txt');

  const pF = view.openAndReloadDocument('f.txt');
  (await waitFor('f.txt')).resolve({ kind: 'text', text: 'FFF', markdown: false, ver: 'v1', meta: 'm1' });
  await pF;
  view.elements.sourcePre.scrollTop = 120;
  const pR = view.reloadPreview();
  const gateR = await waitFor('f.txt');
  assert.equal(gateR.opts.transactional, true);
  gateR.reject(new Error('nope'));
  assert.equal((await pR).status, 'failed');
  assert.equal(view.elements.sourcePre.textContent, 'FFF');
  assert.equal(notes.at(-1), '重新读取失败：nope');
  assert.equal(view.elements.reloadBtn.classList.contains('is-alert'), true);

  const pR2 = view.reloadPreview();
  (await waitFor('f.txt')).resolve({ kind: 'text', text: 'FFF2', markdown: false, ver: 'v2', meta: 'm2' });
  assert.equal((await pR2).status, 'committed');
  assert.equal(view.elements.sourcePre.textContent, 'FFF2');
  assert.equal(view.elements.sourcePre.scrollTop, 120);
  assert.equal(notes.at(-1), '已重新读取原文');
  assert.equal(view.elements.reloadBtn.classList.contains('is-alert'), false);
  assert.deepEqual(calls.map((c) => c.transactional), [false, false, true, true]);
  view.dispose();
});

test('isolated views reuse the single sandboxed #preview-frame; Markdown toggles persist; PDFs show pages, zoom and crop controls', async () => {
  const fake = makeFakePdf({ numPages: 3 });
  const storage = createFakeWindow().localStorage;
  const mdCalls = [];
  const markdownDom = {
    toNodes(src, opts) {
      mdCalls.push(opts);
      const doc = this.doc;
      const p = doc.createElement('p');
      p.textContent = `md:${src}`;
      return p;
    },
  };
  const sources = {
    'site/a.html': { kind: 'frame', url: '/api/raw/tok/site/a.html', docKind: 'html', text: '<p>x</p>', ver: 'v', meta: 'm' },
    'notes.md': { kind: 'text', text: '# Hi', markdown: true, ver: 'v', meta: 'm' },
    'docs/a.pdf': { kind: 'pdf', doc: fake.pdfDoc, geometry: fake.geometry, ver: 'v9', meta: 'm9' },
  };
  const { view, frame, previewHost, doc } = makeViewHarness({ loadFileSource: async (rel) => ({ ...sources[rel] }), markdownDom, storage });
  markdownDom.doc = doc;

  await view.openAndReloadDocument('site/a.html');
  assert.equal(view.previewMode, 'frame');
  assert.ok(view.elements.previewFrame === frame, 'the pre-existing #preview-frame is adopted');
  assert.equal(frame.getAttribute('src'), '/api/raw/tok/site/a.html');
  assert.equal(frame.getAttribute('sandbox'), 'allow-scripts');
  assert.equal(frame.hidden, false);
  assert.equal(findAll(previewHost, (n) => n.tagName === 'IFRAME').length, 1);
  assert.equal(view.setPreviewMode('source'), false);

  await view.openAndReloadDocument('notes.md');
  assert.equal(frame.getAttribute('src'), 'about:blank');
  assert.equal(frame.hidden, true);
  assert.equal(view.previewMode, 'rendered');
  assert.equal(view.elements.renderedPane.querySelector('.mdview').textContent, 'md:# Hi');
  assert.equal(mdCalls[0].doc, true);
  assert.equal(mdCalls[0].ids, true);
  assert.equal(view.setPreviewMode('frame'), false);
  const mdSource = view.elements.mdSourceBtn;
  assert.equal(mdSource.hidden, false);
  assert.equal(mdSource.getAttribute('aria-pressed'), 'false');
  assert.equal(view.setPreviewMode('source'), true);
  assert.equal(mdSource.getAttribute('aria-pressed'), 'true');
  assert.equal(storage.getItem('pv:mdsrc'), '1');
  assert.equal(view.elements.sourcePre.textContent, '# Hi');
  assert.equal(view.zoomStep(1), true);
  assert.equal(view.elements.zoomLabel.textContent, '115%');
  assert.equal(view.elements.sourcePre.style['--pv-pre-fs'], '13.8px');
  mdSource.click();
  assert.equal(view.previewMode, 'rendered');
  assert.equal(mdSource.getAttribute('aria-pressed'), 'false');
  assert.equal(storage.getItem('pv:mdsrc'), '0');
  assert.equal(view.elements.downloadLink.getAttribute('href'), '/api/file?path=notes.md&dl=1');

  await view.openAndReloadDocument('docs/a.pdf');
  assert.equal(view.textZoom, 1, 'text zoom resets for a new document');
  assert.equal(view.previewMode, 'rendered');
  const pages = view.elements.renderedPane.querySelector('.pv-pages');
  assert.equal(pages.querySelectorAll('.pdfpg').length, 3);
  assert.equal(view.elements.pageLabel.textContent, '3 页');
  assert.equal(view.elements.pageLabel.hidden, false);
  assert.equal(view.elements.cropBtn.hidden, false);
  assert.equal(view.elements.zoomLabel.textContent, '100%');
  view.zoomStep(1);
  assert.equal(view.elements.zoomLabel.textContent, '125%');
  assert.equal(view.pdfView.pageElements().length, 3);
  assert.equal(view.pdfView.pageAtAnchor().page, 1);

  await view.openAndReloadDocument('notes.md');
  assert.equal(fake.pdfDoc.destroyed, 1, 'replacing a PDF destroys its pdf.js document');
  assert.equal(view.elements.cropBtn.hidden, true);
  assert.equal(view.elements.pageLabel.hidden, true);
  view.dispose();
});

test('pdf canvas fallback renders pages when vectorPages is false and preview.css never overrides .textLayer', async () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  win.IntersectionObserver = FakeIntersectionObserver;
  let blobSeq = 0;
  win.URL = { createObjectURL: () => `blob:canvas-${++blobSeq}`, revokeObjectURL() {} };
  const fake = makeFakePdf({ numPages: 1 });
  fake.pdfDoc.getPage = async () => ({
    getViewport: ({ scale }) => ({ width: 600 * scale, height: 800 * scale }),
    render: () => ({ promise: Promise.resolve() }),
  });
  const origCreate = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const node = origCreate(tag);
    if (tag === 'canvas') {
      node.getContext = () => ({ fillRect() {} });
      node.toBlob = (cb) => cb(new Blob(['png']));
    }
    return node;
  };
  let fetchCalled = 0;
  const scrollBox = doc.createElement('div');
  const view = createPdfPageView({
    vectorPages: false,
    document: doc,
    window: win,
    scrollBox,
    rel: 'paper.pdf',
    pdfDoc: fake.pdfDoc,
    geometry: fake.geometry,
    fetch: async () => { fetchCalled++; return new Response('', { status: 404 }); },
    pdfLibrary: { loadViewer: async () => ({}) },
  });
  view.mount(scrollBox);
  const pg = view.pageElement(1);
  const img = pg.querySelector('.pdfpage');
  FakeIntersectionObserver.last.fire([[pg, true]]);
  for (let i = 0; i < 6; i++) await tick();
  assert.equal(img.getAttribute('src'), 'blob:canvas-1', 'canvas fallback paints img.src when vectorPages is false');
  assert.equal(fetchCalled, 0, 'vectorPages=false renders via pdf.js directly without hitting /api/pagesvg');
  view.dispose();

  const previewCss = fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../preview/preview.css'), 'utf8');
  assert.doesNotMatch(previewCss, /\.textLayer\b/, 'preview.css must never override vendored pdf_viewer.css .textLayer');
  assert.match(previewCss, /#pvbody\s*>\s*#tpsplit::before/, 'preview.css must widen #tpsplit hitbox via ::before');
});

test('a double click, or two quick taps at one spot, asks the translation to flash the matching sentence once', async () => {
  const fake = makeFakePdf({ numPages: 1 });
  const { doc, view } = makeViewHarness({
    loadFileSource: async () => ({ kind: 'pdf', doc: fake.pdfDoc, geometry: fake.geometry, ver: 'v1', meta: 'm1' }),
  });
  const calls = [];
  const flow = doc.createElement('div');
  await view.openAndReloadDocument('docs/a.pdf');
  view.setTranslateController({
    on: true, active: true, mode: 'both', fontSize: 14, flow,
    canTranslate: () => true, allowBoth: () => {}, setMode: () => {}, setDocument: () => {}, relayout: () => {},
    progress: () => ({ done: 0, total: 0 }), subscribeState: () => () => {},
    flashSentence: (event, original, pdfView) => { calls.push([event.type, original === view.elements.renderedPane, Boolean(pdfView)]); return true; },
  });
  flow.dispatch('dblclick', { timeStamp: 1000 });
  view.elements.renderedPane.dispatch('dblclick', { timeStamp: 1000 });
  for (const timeStamp of [1200, 1400]) flow.dispatch('dblclick', { timeStamp });
  assert.deepEqual(calls.splice(0), Array(4).fill(['dblclick', true, true]), 'every real double click counts');

  const tap = (timeStamp, clientX = 50, pointerType = 'touch') => flow.dispatch('pointerup', { pointerType, isPrimary: true, timeStamp, clientX, clientY: 50 });
  tap(5000); tap(5600); tap(5700, 120); tap(6500, 50, 'mouse'); tap(6600, 50, 'mouse');
  tap(7000); flow.dispatch('pointercancel'); tap(7100);
  assert.equal(calls.length, 0, 'slow or distant taps, mouse clicks and a scroll in between are not a double tap');
  tap(8000); tap(8150, 55);
  flow.dispatch('dblclick', { timeStamp: 8160 });
  assert.deepEqual(calls.map(([type]) => type), ['pointerup'], 'the dblclick some browsers add is not a second flash');
  view.dispose();
  flow.dispatch('dblclick', { timeStamp: 20000 });
  assert.equal(calls.length, 1);
});

test('#tpsplit uses relative delta on wide hitboxes, ignores second pointer, and rolls back without persisting on pointercancel/lostpointercapture', async () => {
  const fake = makeFakePdf({ numPages: 2 });
  const storage = createFakeWindow().localStorage;
  storage.setItem('tp:split', '60');
  const { doc, win, view } = makeViewHarness({
    loadFileSource: async () => ({ kind: 'pdf', doc: fake.pdfDoc, geometry: fake.geometry, ver: 'v1', meta: 'm1' }),
    storage,
  });
  const listeners = new Set();
  const translateCtrl = {
    on: true,
    active: true,
    mode: 'both',
    fontSize: 14,
    flow: doc.createElement('div'),
    canTranslate: () => true,
    allowBoth: () => {},
    setMode(m) { this.mode = m; },
    setDocument: () => {},
    progress: () => ({ done: 0, total: 0 }),
    subscribeState(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    relayout: () => {},
    syncPdfParagraphs: () => true,
    pdfPosition: () => ({ page: 1 }),
    placePage: () => {},
  };
  view.elements.previewRoot.clientWidth = 1000;
  view.elements.previewBody.getBoundingClientRect = () => ({ left: 0, right: 1000, width: 1000, top: 0, bottom: 800, height: 800 });
  await view.openAndReloadDocument('docs/a.pdf');
  view.setTranslateController(translateCtrl);
  for (const fn of listeners) fn();

  const split = view.elements.translateSplit;
  assert.equal(split.hidden, false);

  // Off-center grab at x=612: moving +10px adjusts 60% -> 61% without jumping to 62.2%.
  split.dispatchEvent({ type: 'pointerdown', pointerId: 11, button: 0, isPrimary: true, clientX: 612 });
  win.dispatch('pointermove', { pointerId: 22, clientX: 200 }); // foreign finger ignored
  assert.equal(view.elements.previewBody.style.getPropertyValue('--tp-split'), '60%');
  win.dispatch('pointermove', { pointerId: 11, clientX: 622 });
  assert.equal(view.elements.previewBody.style.getPropertyValue('--tp-split'), '61%');
  win.dispatch('pointercancel', { pointerId: 11 });
  assert.equal(view.elements.previewBody.style.getPropertyValue('--tp-split'), '60%', 'pointercancel restores CSS var');
  assert.equal(storage.getItem('tp:split'), '60', 'pointercancel must roll back without persisting');
  assert.equal(split.classList.contains('is-dragging'), false);

  // Genuine drag commits relative delta once (60 + 5 = 65).
  split.dispatchEvent({ type: 'pointerdown', pointerId: 12, button: 0, isPrimary: true, clientX: 615 });
  win.dispatch('pointermove', { pointerId: 12, clientX: 665 });
  win.dispatch('pointerup', { pointerId: 12, clientX: 665 });
  assert.equal(storage.getItem('tp:split'), '65');

  // Reversed order moves opposite sign (-50px -> +5% -> 70%).
  view.setBothReversed(true);
  split.dispatchEvent({ type: 'pointerdown', pointerId: 13, button: 0, isPrimary: true, clientX: 400 });
  win.dispatch('pointermove', { pointerId: 13, clientX: 350 });
  win.dispatch('pointerup', { pointerId: 13, clientX: 350 });
  assert.equal(storage.getItem('tp:split'), '70');

  // Programmatic cancelSplitDrag rolls back active drag without writing storage.
  split.dispatchEvent({ type: 'pointerdown', pointerId: 14, button: 0, isPrimary: true, clientX: 400 });
  win.dispatch('pointermove', { pointerId: 14, clientX: 300 });
  view.cancelSplitDrag();
  assert.equal(storage.getItem('tp:split'), '70');
  assert.equal(split.classList.contains('is-dragging'), false);
  view.dispose();
});

test('tables: a page table without its divider line is still a table', () => {
  const rows = ['| | Full | Boxes |', '| | room | $K = 4$ | $K = 8$ |', '| \\midrule |', '| Weight (kg) | 44.6 | 0.5 | 1.1 |', '| Cost | | 62 | **31** |'];
  const divided = [rows[0], '| --- | --- | --- | --- |', ...rows.slice(1)];
  assert.equal(divideTables(['Table 1: boxes.', ...rows, '', 'After.'].join('\n')), ['Table 1: boxes.', ...divided, '', 'After.'].join('\n'));
  // The upper header line stops early: its last title stands over the remaining columns.
  const { head, rows: body, groupRows } = planTable(divided);
  assert.deepEqual(head.map((c) => c && [c.text, c.span]), [['', 1], ['Full', 1], ['Boxes', 2], null]);
  assert.equal(head[2].align, 'tp-c');
  assert.deepEqual([body.length, [...groupRows]], [3, [1]]);
  // A rule printed above the header is no header.
  assert.equal(divideTables('| \\toprule |\n| a | b |\n| 1 | 2 |'), '| a | b |\n| --- | --- |\n| 1 | 2 |');
});

test('tables: complete tables, code and single rows are left alone', () => {
  for (const same of [
    '| a | b |\n| --- | :-: |\n| 1 | 2 |', '| a | b |\n|---|---|\n| \\midrule |\n| 1 | 2 |',
    '```\n| a | b |\n| 1 | 2 |\n```', '~~~~\n```\n| a | b |\n| 1 | 2 |\n~~~~', '| only | row |', 'f(x) = |x| and |y|', '| x |\n| y |', '',
  ]) assert.equal(divideTables(same), same);
  // Numbers below a short header are data: nothing says that its title spans them.
  const { head } = planTable(['| | A |', '| --- | --- | --- |', '| g | 1 | 2 |', '| | 3 | 4 |']);
  assert.deepEqual(head.map((c) => c.span), [1, 1, 1]);
});

test('tables: a title followed by blank cells stands over the columns named in the line below', () => {
  const plan = (...lines) => planTable(lines).head.map((c) => c && [c.text, c.span]);
  const sep = '| --- | --- | --- | --- | --- |';
  assert.deepEqual(plan('| Box | Blue | | Red | |', sep, '| | size | $W$ | size | $W$ |', '| A | 1 | 2 | 3 | 4 |'),
    [['Box', 1], ['Blue', 2], null, ['Red', 2], null]);
  // A blank title over a blank name stays a column of its own, and a surplus blank cell is dropped.
  assert.deepEqual(plan('| | Total | Blue | | | |', sep, '| | | $K = 4$ | $K = 8$ | $K = 9$ |', '| A | 1 | 2 | 3 | 4 |'),
    [['', 1], ['Total', 1], ['Blue', 3], null, null]);
  // The line lost the blank over the sizes; a percentage can name a column too.
  assert.deepEqual(plan('| Box | Blue | | Red |', sep, '| | size | 85% | 90% | Acc. |', '| A | 1 | 2 | 3 | 4 |'),
    [['Box', 1], ['', 1], ['Blue', 2], null, ['Red', 1]]);
  // One header line only: blanks are blanks.
  assert.deepEqual(plan('| Box | Blue | | Red | |', sep, '| A | 1 | 2 | 3 | 4 |').map((c) => c[1]), [1, 1, 1, 1, 1]);
  assert.deepEqual(plan('| Box | Blue | | Red | |', sep, '| | 0.5 | 2% | 3 | 4 |').map((c) => c[1]), [1, 1, 1, 1, 1]);
});
