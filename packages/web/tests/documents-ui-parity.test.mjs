import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createMarkdownDom } from '../shared/md-dom.js';
import { applyExactBoxes, growExact, mergeExactBoxes, overlapsY } from '../translate/figbox.js';
import {
  assetTranscribed, buildVectorSvgNode, measureInkBox, structuredHay, untranscribedPart,
} from '../translate/figure-render.js';
import { createFigureController } from '../translate/figures.js';
import { createTexUnitSource, extractTex, texExpand, texMacros, texPrepare } from '../translate/tex-units.js';
import { texMathMd } from '../translate/tex-prep.js';
import { collectTexCalls, texBibMd, texNumber, texResolveStr } from '../translate/tex-build.js';
import { extractHtml, extractNotebook, hasTranslatableDoc } from '../translate/doc-units.js';
import { EXPORT_STRINGS, exportPdfMd, exportTextMd, exportZip } from '../translate/export.js';
import { mountTranslateView } from '../views/translate-view.js';
import {
  createFakeDocument, createFakeStorage, createFakeTimers, findAll, jsonResponse, tick,
} from './helpers/fake-dom.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const VENDOR = path.join(HERE, '..', 'vendor', 'dist');
const settle = async (n = 20) => { for (let i = 0; i < n; i++) await tick(); };
const byClass = (root, cls) => findAll(root, (n) => n.classList?.contains?.(cls));
const noInnerHtml = (root) => findAll(root, (n) => (n.innerHTMLWrites ?? 0) > 0).length === 0;

let ulatexCache = null;
function realUlatex() {
  if (ulatexCache) return ulatexCache;
  const ctx = {};
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(VENDOR, 'unified-latex.min.js'), 'utf8'), ctx);
  ulatexCache = ctx.ULATEX;
  return ulatexCache;
}

function realMarkdownIt() {
  const ctx = vm.createContext({ console, setTimeout, clearTimeout, URL, TextDecoder, TextEncoder, atob, btoa });
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.runInContext(fs.readFileSync(path.join(VENDOR, 'markdown-it.min.js'), 'utf8'), ctx);
  return ctx.markdownit;
}

function fakeApi(routes = {}) {
  const calls = [];
  const api = createApiClient({ fetchImpl: async (p, init) => {
    const body = init?.body ? JSON.parse(init.body) : null;
    calls.push({ path: p, body });
    if (routes[p]) return routes[p](body, calls);
    if (p === '/api/tr/cache') return jsonResponse(body?.get ? { hits: {} } : { ok: true });
    return jsonResponse({ error: 'no_route' }, 404);
  } });
  return { api, calls, bodies: (p) => calls.filter((c) => c.path === p).map((c) => c.body) };
}

function textMarkdown(doc) {
  return { toNodes(src) { const p = doc.createElement('p'); p.appendChild(doc.createTextNode(String(src ?? ''))); return p; } };
}

function canvasDocument() {
  const doc = createFakeDocument();
  const create = doc.createElement;
  doc.createElement = (tag) => {
    const node = create(tag);
    if (tag === 'canvas') { node.getContext = () => ({}); node.toDataURL = () => 'data:image/jpeg;base64,QUJD'; }
    return node;
  };
  return doc;
}

const fakePdfDoc = (pages = 1, items = []) => ({
  numPages: pages,
  fingerprints: ['fp-docs'],
  getPage: async () => ({
    getViewport: ({ scale = 1 }) => ({ width: 600 * scale, height: 800 * scale }),
    getTextContent: async () => ({ items }),
    render: () => ({ promise: Promise.resolve() }),
  }),
});

// ── fixtures ─────────────────────────────────────────────────────────────────────────────────
const TEX_FILES = {
  'paper/sec/intro.tex': '\\section{Introduction}\\label{sec:intro}\nWe study \\mymodel{} which improves robustness across many datasets in practice \\citep{hsu2019}.\n',
  'paper/tables/t1.tex': '\\begin{table}\\centering\n\\begin{tabular}{lcc}\n\\toprule\nMethod & Acc & F1 \\\\\n\\midrule\n\\multicolumn{3}{l}{\\emph{MNIST}} \\\\\nOurs & \\best{97.1} & 0.95 \\\\\n\\bottomrule\n\\end{tabular}\n\\caption{Results on benchmarks with several methods.}\\label{tab:main}\n\\end{table}\n',
};
const TEX_MAIN = [
  '\\documentclass{article}',
  '\\newcommand{\\mymodel}{\\textsc{RoboNet}}',
  '\\newcommand{\\best}[1]{\\textbf{#1}}',
  '\\newtheorem{prop}{Proposition}',
  '\\title{A Study of Robust Networks}',
  '\\begin{document}',
  '\\maketitle',
  '\\input{sec/intro}',
  '% \\input{old/never}',
  'As shown in Section~\\ref{sec:intro} and Table~\\ref{tab:main}, see also \\cref{eq:loss}.',
  '',
  '\\begin{equation}\\label{eq:loss}',
  'L = \\sum_i \\ell(x_i)',
  '\\end{equation}',
  '',
  '\\begin{prop}[Main]\\label{prop:main}',
  'The loss decreases monotonically when the step size is small enough for convergence.',
  '\\end{prop}',
  '',
  '\\input{tables/t1}',
  '\\input{missing/file}',
  '',
  '\\begin{algorithm}',
  '\\caption{Training loop}',
  '\\begin{algorithmic}[1]',
  '\\Require dataset $D$',
  '\\For{each batch $b$}',
  '\\State update $\\theta$ \\Comment{gradient step}',
  '\\EndFor',
  '\\end{algorithmic}',
  '\\end{algorithm}',
  '',
  '\\bibliography{refs}',
  '\\end{document}',
].join('\n');
const BBL = '\\begin{thebibliography}{2}\n\\bibitem[Hsu et~al.(2019)]{hsu2019}\nD.~Hsu and A.~Smith.\n\\newblock Robust nets.\n\\newblock In \\emph{NeurIPS}, 2019.\n\n\\bibitem[Lee(2020)]{lee2020}\nK.~Lee.\n\\newblock Other work.\n\\end{thebibliography}\n';
const TEXBUILD_OK = {
  ok: true, source: 'compiled', citestyle: 'authoryear', bbl: BBL,
  labels: { 'sec:intro': { n: '1', t: 'section' }, 'tab:main': { n: '1', t: 'table' }, 'eq:loss': { n: '1', t: '' }, 'prop:main': { n: '1', t: '' } },
  cites: { hsu2019: { n: '1', y: '2019', s: 'Hsu et al.' }, lee2020: { n: '2', y: '2020', s: 'Lee' } },
  toc: [{ k: 'section', n: '1', t: 'Introduction' }],
  calls: { 'cref:eq:loss': 'Eq. (1)' },
};
const getTexFile = async (p) => TEX_FILES[p] ?? null;

// ── source rules ─────────────────────────────────────────────────────────────────────────────
test('documents UI modules never assign HTML strings and load unified-latex only from the vendored path', () => {
  const names = ['figbox', 'figures', 'figure-render', 'tex-prep', 'tex-units', 'tex-build', 'doc-units', 'export'];
  const forbidden = /\.(?:innerHTML|outerHTML)\s*=|insertAdjacentHTML|from '\.\.\/(?:explainer|control-panel|voice)\//;
  assert.match("el.innerHTML = '<b>x</b>'", forbidden, 'negative control: the scan matches an HTML assignment');
  for (const name of names) {
    const src = fs.readFileSync(new URL(`../translate/${name}.js`, import.meta.url), 'utf8');
    assert.doesNotMatch(src, forbidden, name);
    assert.ok(src.split('\n').length <= 800, `${name}.js stays under 800 lines`);
    for (const m of src.matchAll(/['"`](\/static\/[^'"`]+)['"`]/g)) assert.equal(m[1], '/static/vendor/dist/unified-latex.min.js', name);
  }
});

// ── TeX: \input inlining, macro expansion, AST units on the real vendored parser ─────────────
test('texPrepare inlines \\input (commented ones skipped, missing ones visible) and expands user macros', async () => {
  const asked = [];
  const prepared = await texPrepare(TEX_MAIN, 'paper', { get: async (p) => { asked.push(p); return TEX_FILES[p] ?? null; } });
  assert.deepEqual(asked, ['paper/sec/intro.tex', 'paper/tables/t1.tex', 'paper/missing/file.tex', 'paper/missing/file']);
  assert.match(prepared, /We study \\textsc\{RoboNet\} which/);
  assert.match(prepared, /Ours & \\textbf\{97\.1\} & 0\.95/);
  assert.match(prepared, /% \\input\{old\/never\}/, 'commented \\input is left alone');
  assert.match(prepared, /\\tpmissing\{missing\/file\}/);
  assert.doesNotMatch(prepared, /\\newcommand/, 'definitions are removed before expansion');
  // Whole control words only: \rsH never eats the head of \rsHc; \providecommand never overrides.
  const { defs } = texMacros('\\newcommand{\\rsH}{1.0}\\newcommand{\\rsHc}{2.0}\\providecommand{\\rsH}{9}\\def\\pair#1#2{(#1,#2)}');
  assert.equal(texExpand('\\rsH, \\rsHc, \\pair{a}{b}', defs), '1.0, 2.0, (a,b)');
});

test('extractTex on the real unified-latex AST: sections, cites/refs, theorems, tabulars, algorithms, bib placeholder', async () => {
  const ulatex = realUlatex();
  assert.equal(typeof ulatex.getParser, 'function');
  const units = extractTex(await texPrepare(TEX_MAIN, 'paper', { get: getTexFile }), 'paper', { ulatex });
  const mds = units.map((u) => u.md);
  assert.deepEqual(units.slice(0, 2).map((u) => [u.kind, u.md, u.ckey]), [
    ['tex', '# A Study of Robust Networks', 'tex:# A Study of Robust Networks'],
    ['tex', '## Introduction', 'tex:## Introduction'],
  ]);
  assert.deepEqual(units[1].sec, { k: 'section', star: false });
  assert.ok(mds.includes('We study RoboNet which improves robustness across many datasets in practice [hsu2019].'));
  assert.ok(mds.includes('As shown in Section [sec:intro] and Table [tab:main], see also [cref:eq:loss].'));
  const eq = units.find((u) => u.eq);
  assert.deepEqual([eq.kind, eq.md, eq.labels], ['raw', '$$\nL = \\sum_i \\ell(x_i)\n$$', ['eq:loss']]);
  assert.ok(mds.includes('**Proposition [prop:main] (Main).** The loss decreases monotonically when the step size is small enough for convergence.'));
  assert.ok(mds.includes('| Method | Acc | F1 |\n| --- | --- | --- |\n| *MNIST* |  |  |\n| Ours | **97.1** | 0.95 |'));
  const cap = units.find((u) => u.cap);
  assert.deepEqual([cap.md, cap.float, cap.labels], ['Results on benchmarks with several methods.', 'table', ['tab:main']]);
  assert.ok(mds.includes('*（未能读入 `\\input{missing/file}`：文件不存在或无法读取）*'));
  assert.ok(mds.includes('```algorithm\n**Algorithm 1** Training loop\n   **Require:** dataset $D$\n1: **for** each batch $b$ **do**\n2:   update $\\theta$   ▷ gradient step\n3: **end for**\n```'));
  assert.equal(units.at(-1).bib, true);
  assert.deepEqual(collectTexCalls(units), ['cref:eq:loss']);
  // Negative control: without the preparation chain the \input sections and tables vanish.
  const raw = extractTex(TEX_MAIN, 'paper', { ulatex });
  assert.equal(raw.some((u) => /Introduction|Ours/.test(u.md)), false);
  // No parser: a visible notice, never a silent empty stream.
  assert.deepEqual(extractTex(TEX_MAIN, '', { ulatex: null }).map((u) => u.md), ['*（LaTeX 解析器 unified-latex.min.js 未加载，无法对 .tex 分块）*']);
});

test('texbuild results: section/caption/equation numbering, refs and citations, cref probes, bibliography', () => {
  const ulatex = realUlatex();
  const refs = structuredClone(TEXBUILD_OK);
  const units = [
    { kind: 'tex', text: 'Introduction', sec: { k: 'section', star: false } },
    { kind: 'raw', labels: ['eq:loss'], eq: { name: 'equation', inner: 'L\\label{eq:loss}' } },
    { kind: 'tex', cap: true, float: 'table', labels: ['tab:main'] },
  ];
  texNumber(units, refs);
  assert.deepEqual([units[0].secNo, units[1].eqNo, units[2].capNo], ['1', ['1'], { n: '1', t: 'table' }]);
  assert.equal(refs.labels['eq:loss'].t, 'equation', 'math labels learn their type from our own structure');
  assert.equal(texResolveStr('As shown in Section [sec:intro] and Table [tab:main], see also [cref:eq:loss].', refs),
    'As shown in Section 1 and Table 1, see also Eq. (1).');
  assert.equal(texResolveStr('loss [eq:loss] vs ([eq:loss])', refs), 'loss (1) vs (1)');
  assert.equal(texResolveStr('see [hsu2019, lee2020] and [@hsu2019] and [hsu2019, p. 3] and [0, 1]', refs),
    'see (Hsu et al., 2019; Lee, 2020) and Hsu et al. (2019) and (Hsu et al., 2019, p. 3) and [0, 1]');
  assert.equal(texResolveStr('[hsu2019]', { ...refs, citestyle: 'numeric' }), '[1]');
  // Build failure: raw keys come back, the internal [cref:...] sentinel never reaches the reader.
  assert.equal(texResolveStr('see [cref:eq:loss]', { labels: {}, cites: {}, buildFailed: true }), 'see [eq:loss]');
  assert.equal(texResolveStr('see [cref:eq:loss]', { labels: {}, cites: {} }), 'see [cref:eq:loss]');
  assert.equal(texBibMd(BBL, refs, { ulatex }), '## References\n\n- D. Hsu and A. Smith. Robust nets. In *NeurIPS*, 2019.\n- K. Lee. Other work.');
  assert.equal(texBibMd(BBL, { ...refs, citestyle: 'numeric' }, { ulatex }).split('\n')[2], '- [1] D. Hsu and A. Smith. Robust nets. In *NeurIPS*, 2019.');
  const aligned = texMathMd('align', 'a &= b \\label{e1}\\\\ c &= d \\label{e2}', { e1: { n: '2' }, e2: { n: '3' } });
  assert.match(aligned, /\\begin\{align\*\}[\s\S]*\\tag\{2\}[\s\S]*\\tag\{3\}/);
  assert.equal(texMathMd('align', 'a &= b \\label{e1}', null), '$$\n\\begin{aligned}\na &= b\n\\end{aligned}\n$$');
});

test('the .tex view lazy-loads the vendored parser on activate, posts /api/texbuild and decorates at display time', async () => {
  const ulatex = realUlatex();
  const doc = createFakeDocument();
  const win = {};
  doc.defaultView = win;
  const scripts = [];
  const head = doc.head;
  const append = head.appendChild.bind(head);
  head.appendChild = (node) => {
    append(node);
    if (node.tagName === 'SCRIPT') {
      scripts.push(node.src);
      queueMicrotask(() => { win.ULATEX = ulatex; node.dispatch('load'); });
    }
    return node;
  };
  const server = fakeApi({
    '/api/texbuild': () => jsonResponse(TEXBUILD_OK),
    '/api/translate': (body) => jsonResponse({ results: body.texts.map((t) => ({ ok: true, text: `译：${t}` })) }),
  });
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const timers = createFakeTimers();
  const view = mountTranslateView({ container, api: server.api, document: doc, window: win, fetch: async () => jsonResponse({}, 404),
    markdownDom: textMarkdown(doc), storage: createFakeStorage(), setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    requestFrame: (fn) => timers.setTimeout(fn, 16), getTexFile });
  const probe = view.setDocument({ kind: 'text', rel: 'paper/main.tex', name: 'main.tex', text: TEX_MAIN });
  assert.equal(probe.ok, true);
  assert.deepEqual(scripts, [], 'binding a .tex document never loads the parser');
  view.activate();
  await settle(40);
  assert.deepEqual(scripts, ['/static/vendor/dist/unified-latex.min.js']);
  assert.deepEqual(server.bodies('/api/texbuild'), [{ path: 'paper/main.tex', calls: ['cref:eq:loss'] }]);
  const sent = server.bodies('/api/translate').flatMap((b) => b.texts);
  assert.ok(sent.includes('As shown in Section [sec:intro] and Table [tab:main], see also [cref:eq:loss].'), 'model input keeps keys (cache keys unchanged)');
  const rows = byClass(container, 'tp-unit');
  const srcOf = (needle) => rows.map((r) => byClass(r, 'tp-src')[0]?.textContent ?? '').find((t) => t.includes(needle));
  const zhOf = (needle) => rows.map((r) => byClass(r, 'tp-zh')[0]?.textContent ?? '').find((t) => t.includes(needle));
  assert.equal(srcOf('Introduction'), '1 ## Introduction');
  assert.equal(srcOf('As shown'), 'As shown in Section 1 and Table 1, see also Eq. (1).');
  assert.equal(zhOf('As shown'), '译：As shown in Section 1 and Table 1, see also Eq. (1).');
  assert.equal(srcOf('Results on benchmarks'), 'Table 1: Results on benchmarks with several methods.');
  assert.equal(zhOf('Results on benchmarks'), '表 1: 译：Results on benchmarks with several methods.');
  const raws = byClass(container, 'tp-raw').map((r) => r.textContent);
  assert.ok(raws.some((t) => t.includes('\\tag{1}')), 'numbered equation re-rendered with \\tag');
  assert.ok(raws.some((t) => t.startsWith('## References\n\n- D. Hsu and A. Smith.')));
  assert.deepEqual(view.texState(), { gen: 1, ok: true, source: 'compiled' });
  assert.equal(noInnerHtml(container), true);
  view.dispose();
});

test('a failed /api/texbuild degrades visibly: raw keys, no sentinels, an explicit bibliography notice', async () => {
  const doc = createFakeDocument();
  const server = fakeApi({
    '/api/texbuild': () => jsonResponse({ ok: false, why: 'no-latexmk', rc: null }),
    '/api/translate': (body) => jsonResponse({ results: body.texts.map(() => ({ ok: false, error: 'x' })) }),
  });
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const timers = createFakeTimers();
  const view = mountTranslateView({ container, api: server.api, document: doc, window: {}, fetch: async () => jsonResponse({}, 404),
    markdownDom: textMarkdown(doc), storage: createFakeStorage(), setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    getTexFile, getUlatex: () => realUlatex() });
  view.setDocument({ kind: 'text', rel: 'paper/main.tex', name: 'main.tex', text: TEX_MAIN });
  view.activate();
  await settle(40);
  const srcs = byClass(container, 'tp-src').map((s) => s.textContent);
  assert.ok(srcs.includes('As shown in Section [sec:intro] and Table [tab:main], see also [eq:loss].'));
  assert.equal(srcs.some((t) => t.includes('cref:')), false);
  assert.ok(byClass(container, 'tp-raw').some((r) => r.textContent === '*（无参考文献列表：本机未找到 latexmk。引用和编号显示为原始键名）*'));
  assert.equal(view.texState().ok, false);
  view.dispose();
});

// ── PDF figures: exact XObject boxes and vector folding ──────────────────────────────────────
test('figbox: exact boxes grow over sublabels (not captions or tables above) and replace only overlapping bands', async () => {
  const H = 792;
  const item = (str, topPct, h) => ({ str, transform: [1, 0, 0, h, 100, H - (topPct * H) / 100 - h], width: 80, height: h });
  const tc = { items: [
    item('Body text paragraph above the figure', 10, 8.91), item('More body text in the column', 12, 8.91),
    item('(a) CIFAR-10', 50.3, 6.23), item('Figure 4: Accuracy over training epochs', 52.4, 8.91),
  ] };
  const tcByPage = new Map([[1, { tc, H, W: 612 }]]);
  const grown = growExact({ page: 1, left: 20, top: 30, width: 50, height: 20 }, 1, tcByPage);
  assert.deepEqual([grown.left, grown.width, grown.top], [19.5, 51, 29.6]);
  const bottom = grown.top + grown.height;
  assert.ok(bottom > 51 && bottom < 52.4, `sublabel included, caption excluded (bottom ${bottom})`);
  assert.equal(overlapsY({ top: 30, height: 20 }, { top: 49, height: 5 }), true);
  assert.equal(overlapsY({ top: 30, height: 20 }, { top: 50, height: 5 }), false);

  const units = () => [
    { kind: 'page', page: 1 }, { kind: 'asset', page: 1, top: 28, height: 25 }, { kind: 'asset', page: 1, top: 70, height: 10 },
    { kind: 'page', page: 2 },
  ];
  const merged = mergeExactBoxes(units(), [{ page: 1, left: 20, top: 30, width: 50, height: 20 }]);
  assert.deepEqual(merged.map((u) => [u.kind, u.page, u.exact ?? false, u.top]), [
    ['page', 1, false, undefined], ['asset', 1, true, 30], ['asset', 1, false, 70], ['page', 2, false, undefined],
  ]);
  assert.equal(merged[1].figIdx, 0);

  const ok = fakeApi({ '/api/figbox': () => jsonResponse({ ok: true, boxes: [{ page: 1, left: 20, top: 30, width: 50, height: 20 }] }) });
  const res = await applyExactBoxes({ units: units(), srcPath: 'paper.pdf', api: ok.api });
  assert.deepEqual(ok.bodies('/api/figbox'), [{ path: 'paper.pdf' }]);
  assert.deepEqual([res.ok, res.count, res.units.filter((u) => u.exact).length], [true, 1, 1]);
  for (const reply of [() => jsonResponse({ error: 'boom' }, 500), () => jsonResponse({ ok: false, why: 'qpdf', boxes: [] })]) {
    const down = fakeApi({ '/api/figbox': reply });
    const kept = await applyExactBoxes({ units: units(), srcPath: 'paper.pdf', api: down.api });
    assert.equal(kept.units.filter((u) => u.kind === 'asset').length, 2, 'heuristic bands stay as the fallback');
    assert.equal(kept.units.some((u) => u.exact), false);
  }
  const stale = await applyExactBoxes({ units: units(), srcPath: 'paper.pdf', api: ok.api, isCurrent: () => false });
  assert.equal(stale.why, 'stale');
});

const EVIL_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50" onload="alert(1)"><script>alert(2)</script>'
  + '<g><path d="M0 0L10 10" onclick="x()"/><foreignObject><div>hi</div></foreignObject>'
  + '<a href="javascript:alert(3)"><text>t</text></a><use href="https://evil/x.svg#a"/><use href="#ok"/></g></svg>';

test('figvec SVG is sanitized through shared/render.js before it becomes DOM (negative control: script/onload stripped)', () => {
  assert.match(EVIL_SVG, /<script>|onload=|onclick=|foreignObject|javascript:/, 'negative control: the fixture is hostile');
  const doc = createFakeDocument();
  const built = buildVectorSvgNode(EVIL_SVG, { document: doc });
  assert.equal(built.clean, '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><g><path d="M0 0L10 10"/><a><text>t</text></a><use href="#ok"/></g></svg>');
  assert.deepEqual([built.svg.getAttribute('width'), built.svg.getAttribute('height'), built.svg.getAttribute('class')], ['100', '50', 'tp-asset']);
  const all = findAll(built.svg, () => true);
  assert.equal(all.some((n) => /^(SCRIPT|FOREIGNOBJECT)$/i.test(n.tagName)), false);
  assert.equal(all.some((n) => n.getAttribute?.('onload') != null || n.getAttribute?.('onclick') != null), false);
  assert.equal(buildVectorSvgNode('<div>not svg</div>', { document: doc }), null);
});

function countingSvgParser(doc) {
  const parses = [];
  let instances = 0;
  class Parser {
    constructor() { instances++; }
    parseFromString(markup, type) {
      parses.push([markup, type]);
      const svg = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
      svg.localName = 'svg';
      svg.setAttribute('viewBox', '0 0 100 50');
      return { documentElement: svg };
    }
  }
  doc.defaultView = { DOMParser: Parser };
  return { Parser, parses, get instances() { return instances; } };
}

test('buildVectorSvgNode skips sanitization only for trusted SVG and reuses the parser', () => {
  const doc = createFakeDocument();
  const parser = countingSvgParser(doc);
  const raw = '<svg viewBox="0 0 100 50"></svg>';
  const opts = { document: doc, sanitized: true };
  const first = buildVectorSvgNode(raw, opts);
  const second = buildVectorSvgNode(raw, opts);
  assert.equal(first.clean, raw);
  assert.notEqual(first.svg, second.svg);
  assert.equal(parser.instances, 1);
  assert.deepEqual(parser.parses, [[raw, 'image/svg+xml'], [raw, 'image/svg+xml']]);
  for (const rejected of [null, '<div><svg/></div>', ' <svg/>', '<svg-other/>']) {
    assert.equal(buildVectorSvgNode(rejected, opts), null);
  }
  assert.equal(buildVectorSvgNode(raw, { sanitized: true }), null);
  assert.equal(parser.parses.length, 2, 'rejected inputs never reach the parser');
  assert.ok(buildVectorSvgNode(raw, { document: doc }));
  assert.equal(parser.parses.length, 4, 'the default path still sanitizes before building');
  assert.equal(parser.instances, 2, 'only the sanitizer instantiated a second parser');
});

test('figUnpark parses cached clean SVG once and rebuilds a fresh node after parking', async () => {
  const doc = createFakeDocument();
  const { Parser, parses } = countingSvgParser(doc);
  const flow = doc.body.appendChild(doc.createElement('div'));
  const holder = flow.appendChild(doc.createElement('div'));
  const ctl = createFigureController({ document: doc, DOMParser: Parser, IntersectionObserver: null,
    fetch: async () => new Response('<svg viewBox="0 0 100 50"/>'),
    getState: () => ({ flow, srcKind: 'pdf', rel: 'paper.pdf' }) });
  const unit = { page: 1 };
  assert.equal(await ctl._internal.tryVector(unit, holder, { left: 0, top: 0, width: 50, height: 25 }), 'ok');
  const original = holder.firstChild;
  assert.equal(parses.length, 2, 'fetch response is sanitized, then parsed for rendering');
  assert.equal(ctl._internal.figPark(holder), true);
  assert.equal(original.parentNode, null);
  assert.ok(holder.firstChild.classList.contains('tp-parked'));
  assert.equal(holder.firstChild.style.aspectRatio, '100 / 50');
  assert.equal(ctl._internal.figUnpark(holder), true);
  assert.equal(holder.firstChild.tagName, 'SVG');
  assert.notEqual(holder.firstChild, original);
  assert.deepEqual(parses.slice(2), [[unit.vecSvg, 'image/svg+xml']]);
});

test('tryVector: 200 inserts sanitized SVG, 204 is final, 5xx retries; a final-no degrades to a high-res raster', async () => {
  const doc = canvasDocument();
  const flow = doc.createElement('div');
  doc.body.appendChild(flow);
  const posts = [];
  let reply = () => new Response(EVIL_SVG, { status: 200 });
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    posts.push(body);
    return body.reject ? new Response(null, { status: 204 }) : reply();
  };
  const timers = createFakeTimers();
  const ctl = createFigureController({ document: doc, window: null, fetch: fetchImpl, setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout, IntersectionObserver: null,
    getState: () => ({ pdfDoc: fakePdfDoc(3), units: [], rel: 'paper.pdf', srcKind: 'pdf', on: true, task: 1, flow }) });
  const m = { left: 10, top: 20, width: 50, height: 30 };
  const holder = doc.createElement('div');
  flow.appendChild(holder);
  const u = { kind: 'asset', page: 3, exact: true };
  assert.equal(await ctl._internal.tryVector(u, holder, m), 'ok');
  assert.deepEqual(posts[0], { path: 'paper.pdf', page: 3, box: m });
  assert.equal(holder.children[0].tagName, 'SVG');
  assert.equal(findAll(holder, (n) => /^(SCRIPT|FOREIGNOBJECT)$/i.test(n.tagName)).length, 0);
  assert.doesNotMatch(u.vecSvg, /script|onload|javascript/);
  assert.equal(u.vector, true);

  reply = () => new Response(null, { status: 204 });
  const h2 = doc.createElement('div');
  flow.appendChild(h2);
  assert.equal(await ctl._internal.tryVector({ kind: 'asset', page: 1 }, h2, m), 'final-no');
  reply = () => new Response('busy', { status: 503 });
  assert.equal(await ctl._internal.tryVector({ kind: 'asset', page: 1 }, h2, m), 'retry');

  reply = () => new Response(null, { status: 204 });
  const h3 = doc.createElement('div');
  flow.appendChild(h3);
  ctl._internal.revectorize({ kind: 'asset', page: 2, exact: true }, h3, m);
  await ctl._internal.revectorQueue;
  assert.equal(h3.children[0].tagName, 'CANVAS');
  assert.equal(h3.children[0].className, 'tp-asset');
  assert.ok(posts.some((p) => /^verdict final-no try1 svg=0/.test(p.reject ?? '')), 'the device verdict is reported once');
});

test('ink measurement, asset reconciliation and scanned-page stage-3 figure placement', async () => {
  const W = 100;
  const H = 100;
  const ink = (x, y) => (y === 5) || (y >= 30 && y <= 60 && x >= 20 && x <= 70);
  const canvasOf = (fn) => ({ width: W, height: H, getContext: () => ({ getImageData: (sx, sy, sw, sh) => {
    const data = new Uint8ClampedArray(sw * sh * 4).fill(255);
    for (let y = 0; y < sh; y++) for (let x = 0; x < sw; x++) if (fn(sx + x, sy + y)) data.fill(0, (y * sw + x) * 4, (y * sw + x) * 4 + 3);
    return { data, width: sw, height: sh };
  } }) });
  const full = { left: 0, top: 0, width: 100, height: 100 };
  assert.deepEqual(measureInkBox(canvasOf(ink), full), { left: 20, top: 30, width: 51, height: 31 }, 'the 1-px rule is dropped');
  assert.equal(measureInkBox(canvasOf(() => false), full), null);
  assert.equal(measureInkBox(canvasOf((x, y) => y === 5), full), null, 'rule-only band is empty');

  const pages = [{ kind: 'page', page: 1, en: '| Method | Accuracy | Precision | Recall |\n|---|---|---|---|\n| Baseline | 0.812 | 0.774 | 0.701 |\n| Ours | 0.912 | 0.874 | 0.801 |' }];
  const hay = structuredHay(pages, 1);
  const band = { top: 10, height: 30, bandText: 'Method Accuracy Precision Recall Baseline 0.812 0.774 0.701 Ours 0.912 0.874 0.801 Loss Epoch',
    bandRows: [{ t: 11, s: 'Method Accuracy Precision Recall' }, { t: 13, s: 'Baseline 0.812 0.774 0.701' },
      { t: 15, s: 'Ours 0.912 0.874 0.801' }, { t: 25, s: 'Loss' }, { t: 35, s: 'Epoch' }] };
  assert.equal(assetTranscribed(band, hay), true);
  assert.equal(assetTranscribed({ bandText: 'iterations gradient norm smoothing window validation curve epoch' }, hay), false);
  const part = untranscribedPart(band, hay);
  assert.equal(part.top + part.height, 40, 'the figure end of the band keeps its boundary');
  assert.equal(part.rows.at(-1).s, 'Epoch');
  assert.equal(assetTranscribed({ bandText: band.bandText }, ''), false, 'no stage-1 output yet: keep the band');

  const doc = createFakeDocument();
  const flow = doc.createElement('div');
  doc.body.appendChild(flow);
  const pu = { kind: 'page', page: 1, idx: 0, el: doc.createElement('div') };
  const cap = doc.createElement('div');
  cap.className = 'tp-figcap';
  pu.el.appendChild(cap);
  flow.appendChild(pu.el);
  const units = [pu];
  const server = fakeApi({ '/api/translate': () => jsonResponse({ figures: [{ left: 10, top: 20, width: 50, height: 30 }] }) });
  const timers = createFakeTimers();
  const ctl = createFigureController({ document: doc, window: null, fetch: null, api: server.api, pageImage: async () => 'QUJD',
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout, IntersectionObserver: null,
    getState: () => ({ pdfDoc: null, units, rel: 'scan.pdf', srcKind: 'pdf', on: true, task: 7, flow }) });
  ctl._internal.placeFigures(1);
  await settle();
  ctl._internal.placeFigures(1);
  await settle();
  assert.deepEqual(server.bodies('/api/translate'), [{ stage: 3, target: 'zh-Hans', image: 'QUJD', mime: 'image/jpeg' }]);
  assert.deepEqual(units.slice(1).map((u) => [u.kind, u.exact, u.geo, u.figIdx, u.left, u.top, u.width, u.height]),
    [['asset', true, true, 0, 10, 20, 50, 30]]);
  assert.equal(flow.children[1], units[1].el, 'the new asset box sits right after its page');
});

// ── HTML / ipynb units ───────────────────────────────────────────────────────────────────────
const HTML_DOC = `<html><head><title>T</title><style>p{}</style><script>alert(1)</script></head><body>
<h1>Results</h1>
<p>This paragraph explains the <strong>main</strong> method with enough English words to translate <a href="https://example.com/x">link</a> and <a href="rel.html">rel</a>.</p>
<pre><code class="language-python">print(1)</code></pre>
<table><caption>Accuracy across the three benchmark datasets used</caption><tr><th>A</th><th>B</th></tr><tr><td>1|2</td><td>3</td></tr></table>
<img src="img/fig1.png" alt="Figure one">
<p>Inline math <span class="katex"><annotation encoding="application/x-tex">x^2</annotation></span> appears in this sentence about convergence rates overall.</p>
<math display="block"><semantics><mi>y</mi><annotation encoding="application/x-tex">y=mx+b</annotation></semantics></math>
<ul><li>First item describing the approach in sufficient detail here<ul><li>Nested item that also has enough English text to qualify</li></ul></li></ul>
<div hidden><p>Hidden paragraph that should never be extracted at all ever</p></div>
<p>这是一个中文段落，不需要翻译，因为它已经是中文了。</p>
</body></html>`;

test('HTML units: headings, prose, code, tables with captions, figures, math, nested lists; scripts and hidden nodes dropped', () => {
  const units = extractHtml(HTML_DOC, 'docs');
  assert.deepEqual(units.map((u) => [u.kind, u.md ?? u.path, u.depth ?? 0, u.cap ?? false]), [
    ['tex', '# Results', 0, false],
    ['tex', 'This paragraph explains the **main** method with enough English words to translate [link](https://example.com/x) and rel.', 0, false],
    ['raw', '```python\nprint(1)\n```', 0, false],
    ['tex', 'Accuracy across the three benchmark datasets used', 0, true],
    ['raw', '| A | B |\n| --- | --- |\n| 1\\|2 | 3 |', 0, false],
    ['fig', 'docs/img/fig1.png', 0, false],
    ['tex', 'Inline math $x^2$ appears in this sentence about convergence rates overall.', 0, false],
    ['raw', '$$y=mx+b$$', 0, false],
    ['tex', '- First item describing the approach in sufficient detail here', 0, false],
    ['tex', '- Nested item that also has enough English text to qualify', 1, false],
    ['raw', '这是一个中文段落，不需要翻译，因为它已经是中文了。', 0, false],
  ]);
  assert.equal(units[0].ckey, 'html:# Results');
  assert.equal(units.some((u) => /alert|Hidden paragraph/.test(u.md ?? '')), false);
  assert.equal(hasTranslatableDoc('html', HTML_DOC), true);
  assert.equal(hasTranslatableDoc('html', '<p>这是一个中文段落，不需要翻译，因为它已经是中文了。</p>'), false);
});

test('ipynb units: markdown cells (real markdown-it), attachments, code, ANSI-free streams, images, HTML data, widgets, errors', () => {
  const doc = createFakeDocument();
  const markdownDom = createMarkdownDom({ markdownIt: realMarkdownIt(), document: doc, IntersectionObserver: null });
  const nb = {
    metadata: { language_info: { name: 'python' } },
    cells: [
      { cell_type: 'markdown', source: ['# Data Loading\n'] },
      { cell_type: 'markdown', source: 'We load the dataset and normalize every feature before training the model.\n\n![plot](attachment:plot.png)', attachments: { 'plot.png': { 'image/png': 'iVBORw0KGgo=' } } },
      { cell_type: 'code', source: ['import numpy as np\n', 'x = 1'], outputs: [
        { output_type: 'stream', text: ['\u001b[31mhello\u001b[0m\n'] },
        { output_type: 'display_data', data: { 'image/png': 'AAAA\n' } },
        { output_type: 'execute_result', data: { 'text/html': '<table><tr><th>col</th></tr><tr><td>Some long English cell text here that is data</td></tr></table><p>Some long English paragraph output from the cell here.</p>' } },
        { output_type: 'display_data', data: { 'application/vnd.jupyter.widget-view+json': {} } },
        { output_type: 'error', ename: 'ValueError', evalue: 'bad', traceback: ['\u001b[31mValueError\u001b[0m: bad'] },
      ] },
      { cell_type: 'raw', source: 'raw text' },
    ],
  };
  const units = extractNotebook(nb, 'nbs', { markdownDom });
  assert.deepEqual(units.map((u) => [u.cell, u.kind, u.md ?? u.data]), [
    [0, 'tex', '# Data Loading'],
    [1, 'tex', 'We load the dataset and normalize every feature before training the model.'],
    [1, 'fig', 'data:image/png;base64,iVBORw0KGgo='],
    [2, 'raw', '```python\nimport numpy as np\nx = 1\n```'],
    [2, 'raw', '```\nhello\n```'],
    [2, 'fig', 'data:image/png;base64,AAAA'],
    [2, 'raw', '| col |\n| --- |\n| Some long English cell text here that is data |'],
    [2, 'raw', 'Some long English paragraph output from the cell here.'],
    [2, 'raw', '*交互输出 · 见原页*'],
    [2, 'raw', '```\nValueError: bad\n```'],
    [3, 'raw', '```\nraw text\n```'],
  ]);
  assert.equal(units[0].ckey, 'nb:# Data Loading', 'notebook keys keep the legacy nb: prefix');
  assert.equal(hasTranslatableDoc('ipynb', JSON.stringify(nb), { markdownDom }), true);
  assert.equal(hasTranslatableDoc('ipynb', JSON.stringify({ cells: [{ cell_type: 'code', source: 'x = 1' }] }), { markdownDom }), false);
  assert.equal(hasTranslatableDoc('ipynb', '{not json'), false);
});

// ── ZIP export ───────────────────────────────────────────────────────────────────────────────
test('exportZip asks before exporting unfinished work, posts {name, files} and downloads the one-time URL', async () => {
  const units = [
    { kind: 'tex', md: 'Hello [sec:a] world', ckey: 'k1', zh: '你好 [sec:a]' },
    { kind: 'tex', md: 'Untranslated paragraph', ckey: 'k2' },
    { kind: 'raw', md: '$$x$$' },
    { kind: 'fig', vector: true, vecSvg: '<svg/>' },
    { kind: 'note', text: 'side note', zh: '' },
  ];
  const asks = [];
  const notes = [];
  const downloads = [];
  const server = fakeApi({ '/api/export/zip': () => jsonResponse({ ok: true, url: '/api/export/get?t=abc' }) });
  const run = (ask, srv = server) => exportZip({ units, srcKind: 'tex', srcPath: 'paper/main.tex', texRefs: { labels: { 'sec:a': { n: '2' } } },
    ask: async (msg, ok) => { asks.push([msg, ok]); return ask; }, notify: (m) => notes.push(m), api: srv.api, download: (u) => downloads.push(u) });
  assert.deepEqual(await run(false), { ok: false, aborted: true });
  assert.deepEqual(asks, [['还有 1/2 未翻译，未翻译部分为原文。', '导出']]);
  assert.equal(server.bodies('/api/export/zip').length, 0, 'cancel sends nothing');
  assert.deepEqual(await run(true), { ok: true, url: '/api/export/get?t=abc' });
  assert.deepEqual(server.bodies('/api/export/zip'), [{ name: 'main', files: [
    { path: 'main.md', text: '你好 2\n\nUntranslated paragraph\n\n$$x$$\n\n![](assets/fig-1.svg)\n\n> side note' },
    { path: 'assets/fig-1.svg', b64: Buffer.from('<svg/>').toString('base64') },
  ] }]);
  assert.deepEqual(downloads, ['/api/export/get?t=abc']);
  assert.deepEqual(notes.slice(-2), [EXPORT_STRINGS.packing, '已导出 main.zip']);

  const broken = fakeApi({ '/api/export/zip': () => jsonResponse({ error: 'too_large' }, 500) });
  assert.equal((await run(true, broken)).error, '导出失败：服务端 500');
  const noUrl = fakeApi({ '/api/export/zip': () => jsonResponse({ ok: true }) });
  assert.equal((await run(true, noUrl)).error, '导出失败：服务端未返回下载地址');
  assert.deepEqual(downloads, ['/api/export/get?t=abc'], 'failures never navigate');
});

test('export Markdown keeps untranslated text, code and tables; PDF figures map to page assets in layout order', () => {
  const src = 'First English paragraph that was translated by the model service.\n\n```\ncode block\n```\n\n| a | b |\n|---|---|\n\nSecond paragraph stays.';
  const units = [{ kind: 'flow', text: 'First English paragraph that was translated by the model service.', zh: '第一段译文。' }];
  assert.equal(exportTextMd(units, src).md, '第一段译文。\n\n```\ncode block\n```\n\n| a | b |\n|---|---|\n\nSecond paragraph stays.');
  const p1 = { kind: 'page', page: 1, text: 'layer', en: 'Alpha block text for the first page.\n@@B\n[[FIGURE]] Figure 1: Overview.', zh: '@@1\n甲段译文。\n@@2\n[[FIGURE]] 图 1：概览。' };
  const p2 = { kind: 'page', page: 2, text: 'page two text layer' };
  const md = exportPdfMd([p1, { kind: 'asset', page: 1, el: {}, filled: true, top: 30, vector: true, vecSvg: '<svg/>' }, p2]);
  assert.equal(md.md, '\n<!-- p1 -->\n\n甲段译文。\n\n![](assets/p1-k1.svg) 图 1：概览。\n\n<!-- p2 -->\n\npage two text layer');
  assert.deepEqual(md.assets.map((a) => a.name), ['assets/p1-k1.svg']);
});

test('view.exportZip uses the inline confirmation bar and the PDF view merges /api/figbox exact boxes', async () => {
  const doc = createFakeDocument();
  const server = fakeApi({
    '/api/translate': (body) => jsonResponse({ results: body.texts.map((t, i) => (i ? { ok: false, error: 'x' } : { ok: true, text: '译文。' })) }),
    '/api/export/zip': () => jsonResponse({ ok: true, url: '/api/export/get?t=z' }),
  });
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const timers = createFakeTimers();
  const downloads = [];
  const view = mountTranslateView({ container, api: server.api, document: doc, window: {}, fetch: async () => jsonResponse({}, 404),
    markdownDom: createMarkdownDom({ document: doc, markdownIt: null }), storage: createFakeStorage(),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout, download: (u) => downloads.push(u) });
  const english = (s) => `${s} sentence explains the method in plain English prose with many words for translation.`;
  view.setDocument({ kind: 'text', rel: 'notes/a.txt', name: 'a.txt', text: `${english('One')}\n\n${english('Two')}` });
  view.activate();
  await settle();
  const pending = view.exportZip();
  await settle();
  const bar = byClass(container, 'tp-ask')[0];
  assert.equal(bar.children[0].textContent, '还有 1/2 未翻译，未翻译部分为原文。');
  bar.children[2].click();
  assert.equal((await pending).ok, true);
  assert.deepEqual(server.bodies('/api/export/zip')[0], { name: 'a', files: [{ path: 'a.md', text: `译文。\n\n${english('Two')}` }] });
  assert.deepEqual(downloads, ['/api/export/get?t=z']);
  view.dispose();

  const pdfDoc = canvasDocument();
  const pdfServer = fakeApi({
    '/api/figbox': () => jsonResponse({ ok: true, boxes: [{ page: 1, left: 10, top: 20, width: 60, height: 30 }] }),
    '/api/translate': () => jsonResponse({ results: [{ ok: false, error: 'x' }] }),
  });
  const box = pdfDoc.createElement('div');
  pdfDoc.body.appendChild(box);
  const pv = mountTranslateView({ container: box, api: pdfServer.api, document: pdfDoc, window: {},
    fetch: async () => new Response(null, { status: 204 }), markdownDom: createMarkdownDom({ document: pdfDoc, markdownIt: null }),
    storage: createFakeStorage(), setTimer: timers.setTimeout, clearTimer: timers.clearTimeout });
  pv.setDocument({ kind: 'pdf', rel: 'paper.pdf', name: 'paper.pdf', doc: fakePdfDoc(1, [{ str: 'Body.', transform: [1, 0, 0, 10, 50, 700], width: 25, height: 10, hasEOL: true }]) });
  pv.activate();
  await settle(40);
  assert.deepEqual(pdfServer.bodies('/api/figbox'), [{ path: 'paper.pdf' }]);
  assert.deepEqual(pv.units.slice(0, 2).map((u) => [u.kind, u.exact ?? false, u.figIdx]), [['page', false, undefined], ['asset', true, 0]]);
  const exactBox = pv.units[1];
  assert.equal(pv.units.slice(2).some((u) => u.kind === 'asset' && overlapsY(exactBox, u)), false,
    'bands overlapping the exact box are replaced; others stay');
  assert.ok(byClass(box, 'tp-assetbox').length >= 1);
  pv.dispose();
});

test('createTexUnitSource probes without loading the parser and resolves the stamped vendored URL on build', async () => {
  const calls = [];
  const src = createTexUnitSource({ document: createFakeDocument(), window: { __ASSET_URLS: { 'unified-latex.min.js': '/static/vendor/dist/unified-latex.min.js?v=42' } },
    loadScript: async (url, opts) => { calls.push([url, opts.globalName]); return realUlatex(); }, getFile: getTexFile });
  assert.deepEqual(src.probe({ rel: 'paper/main.tex', text: TEX_MAIN }), { ok: true });
  assert.deepEqual(src.probe({ rel: 'x.tex', text: '   ' }), { ok: false, reason: '此文件没有可翻译的内容' });
  assert.deepEqual(calls, []);
  const units = await src.build({ rel: 'paper/main.tex', text: TEX_MAIN });
  assert.deepEqual(calls, [['/static/vendor/dist/unified-latex.min.js?v=42', 'ULATEX']]);
  assert.ok(units.some((u) => u.md === '## Introduction'));
  assert.equal(await src.build({ rel: 'paper/main.tex', text: TEX_MAIN }, { isCurrent: () => false }), null);
});

test('figures controller narrows public surface, fences askFigures task before await, and clears vector retry timers on reset', async () => {
  const doc = canvasDocument();
  const flow = doc.createElement('div');
  doc.body.appendChild(flow);
  const pu = { kind: 'page', page: 1, idx: 0, el: doc.createElement('div') };
  const cap = doc.createElement('div');
  cap.className = 'tp-figcap';
  pu.el.appendChild(cap);
  flow.appendChild(pu.el);
  const units = [pu];
  let currentTask = 1;
  let resolvePageImg;
  const pageImage = () => new Promise((r) => { resolvePageImg = r; });
  const server = fakeApi({ '/api/translate': () => jsonResponse({ figures: [{ left: 0, top: 10, width: 50, height: 20 }] }) });
  const timers = createFakeTimers();
  const ctl = createFigureController({
    document: doc, window: null, api: server.api, pageImage,
    fetch: async () => new Response('busy', { status: 503 }),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout, IntersectionObserver: null,
    getState: () => ({ pdfDoc: fakePdfDoc(1), units, rel: 'scan.pdf', srcKind: 'pdf', on: true, task: currentTask, flow }),
  });
  // Narrowed public surface (#20): internal helpers are not top-level methods.
  for (const hidden of ['makeBase', 'pageShot', 'cropInto', 'tryVector', 'figSkip', 'revectorize', 'figPark', 'figUnpark', 'askFigures', 'placeFigures', 'revectorQueue']) {
    assert.equal(hidden in ctl, false, `${hidden} is not on the public surface`);
  }
  // Stale task before pageImage resolves must not post stage 3 or mutate units (#4).
  ctl._internal.placeFigures(1);
  currentTask = 2;
  resolvePageImg('QUJD');
  await settle();
  assert.equal(server.bodies('/api/translate').length, 0);
  assert.equal(units.length, 1);

  // Vector retry timers are aborted on reset().
  const holder = doc.createElement('div');
  flow.appendChild(holder);
  ctl._internal.revectorize({ kind: 'asset', page: 1, exact: true }, holder, { left: 0, top: 0, width: 50, height: 30 });
  await ctl._internal.revectorQueue;
  assert.ok(timers.pendingCount > 0, '503 schedules a bounded vector retry timer');
  ctl.reset();
  assert.equal(timers.pendingCount, 0, 'reset aborts outstanding vector retry timers');
});
