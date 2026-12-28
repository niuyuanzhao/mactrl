import assert from 'node:assert/strict';
import test from 'node:test';
import { createSentenceLink } from '../translate/sentence-link.js';
import { createFakeDocument, createFakeTimers, createFakeWindow } from './helpers/fake-dom.mjs';

class Highlight extends Set {
  constructor(...ranges) { super(ranges); }
}

// A page-shaped stream: every block is [Chinese, English]; '$' marks a formula on either side.
function harness({ reduced = false } = {}) {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const timers = createFakeTimers();
  const lit = new Map();
  Object.assign(win, { Highlight, CSS: { highlights: lit }, matchMedia: () => ({ matches: reduced }) });
  const flow = doc.createElement('div');
  const original = doc.createElement('div');
  doc.body.append(flow, original);
  const units = [];
  let caret = null;
  doc.caretPositionFromPoint = () => caret;
  const texts = (root) => (root.nodeType === 3 ? [root] : root.children.flatMap(texts));
  doc.createRange = () => {
    const range = { getBoundingClientRect: () => ({ top: 10, bottom: 20, height: 10, width: 10 }) };
    const at = (node, offset, side) => { range[side] = { node: texts(node)[side === 'from' ? 0 : texts(node).length - 1] ?? node, offset }; };
    range.setStart = (node, offset) => at(node, offset, 'from');
    range.setEnd = (node, offset) => at(node, offset, 'to');
    range.setStartBefore = (node) => at(node, 0, 'from');
    range.setEndAfter = (node) => at(node, Infinity, 'to');
    range.selectNodeContents = (node) => { range.setStartBefore(node); range.setEndAfter(node); };
    range.toString = () => {
      const all = texts(doc.body);
      const [a, b] = [all.indexOf(range.from.node), all.indexOf(range.to.node)];
      return all.slice(a, b + 1).map((n, i) => n.data.slice(i ? 0 : range.from.offset, i === b - a ? range.to.offset : undefined)).join('');
    };
    return range;
  };
  const el = (tag, cls, ...kids) => {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    for (const kid of kids) node.appendChild(typeof kid === 'string' ? doc.createTextNode(kid) : kid);
    return node;
  };
  const rich = (tag, text) => el(tag, '', ...text.split(/(\$[^$]*\$)/).filter(Boolean)
    .map((part) => (part[0] === '$' ? el('span', 'tp-math', part.slice(1, -1)) : part)));
  const block = (zh, en) => el('div', 'tp-blk', rich('p', zh), ...(en ? [el('div', 'tp-src', rich('p', en))] : []));
  const page = (n, ...blocks) => {
    const box = el('div', 'tp-unit', el('div', 'tp-zh', ...blocks));
    box.dataset.i = String(units.length);
    units.push({ kind: 'page', page: n, el: box });
    flow.appendChild(box);
    return blocks;
  };
  const pdf = new Map();
  const pdfPage = (n, ...lines) => {
    const spans = lines.map((line) => el('span', '', line));
    const box = el('div', 'pdfpg', el('div', 'textLayer', ...spans));
    box.dataset.n = String(n);
    original.appendChild(box);
    pdf.set(n, spans);
    return spans;
  };
  const link = createSentenceLink({ document: doc, window: win, flow, getUnits: () => units,
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout });
  /** Double-click the character that starts `word`; returns the texts that light up, or null. */
  const click = (word, { both = false, root = doc.body } = {}) => {
    const node = texts(root).find((n) => n.data.includes(word));
    caret = { offsetNode: node, offset: node.data.indexOf(word) };
    link.clear();
    const found = link.flash({ target: node.parentNode, clientX: 1, clientY: 1 },
      both ? { original, pdfView: { textSpans: (n) => pdf.get(n) ?? [], pageElement: () => null } } : {});
    if (!found) assert.equal(lit.has('tpflash'), false);
    return lit.has('tpflash') ? [...lit.get('tpflash')].map(String) : null;
  };
  return { click, page, pdfPage, block, el, lit, timers, flow, original, link, win, pdf };
}

const ZH = '缓存保存最近的结果。命中时直接返回 $h$，不再计算。否则重新计算。';
const EN = 'The cache keeps recent results. On a hit it returns $h$ and computes nothing. Otherwise it computes again.';

test('a double click lights the matching sentence in the other language, formulas included, then fades', () => {
  const h = harness();
  h.page(1, h.block(ZH, EN), h.block('没有原文的一段。'));
  assert.deepEqual(h.click('直接'), ['On a hit it returns h and computes nothing.']);
  assert.deepEqual(h.click('Otherwise'), ['否则重新计算。']);
  assert.deepEqual(h.click('h', { root: h.flow.querySelector('.tp-src .tp-math') }), ['命中时直接返回 h，不再计算。']);
  h.timers.advance(5000);
  assert.equal(h.lit.has('tpflash'), false, 'the highlight goes away by itself');
  assert.equal(h.click('没有原文'), null);
  h.click('直接');
  h.link.clear();
  assert.equal(h.lit.size, 0);
  assert.equal(h.timers.pendingCount, 0);
  delete h.win.CSS.highlights;
  assert.equal(h.link.flash({ target: h.flow.querySelector('p'), clientX: 1, clientY: 1 }), false, 'old browsers simply do nothing');
});

test('blinks once, or stays lit when the reader asked for reduced motion', () => {
  for (const [reduced, states] of [[false, [true, false, true]], [true, [true, true, true]]]) {
    const h = harness({ reduced });
    h.page(1, h.block(ZH, EN));
    h.click('直接');
    const seen = [h.lit.has('tpflash')];
    for (const ms of [300, 150]) { h.timers.advance(ms); seen.push(h.lit.has('tpflash')); }
    assert.deepEqual(seen, states);
  }
});

test('table cells pair by position', () => {
  const h = harness();
  const table = (...cells) => {
    const tds = cells.map((c, i) => Object.assign(h.el('td', '', c), { cellIndex: i }));
    const row = Object.assign(h.el('tr', '', ...tds), { cells: tds, rowIndex: 0 });
    return Object.assign(h.el('table', '', row), { rows: [row] });
  };
  h.page(1, h.el('div', 'tp-blk', table('方法', '误差'), h.el('div', 'tp-src tp-src-table', table('Method', 'Error'))));
  assert.deepEqual(h.click('误差'), ['Error']);
  assert.deepEqual(h.click('Method'), ['方法']);
});

test('beside the PDF, sentences are found across line breaks, hyphens, accents and repeated citations', () => {
  const h = harness();
  const en = 'Earlier work stores every result (Novák et al., 2016; Lind et al., 2021). Our cache keeps only recent '
    + 'results (Novák et al., 2016; Lind et al., 2021). The remaining entries are recomputed (Lind et al., 2021).';
  h.page(1, h.block('早期工作保存每个结果（Novák et al., 2016; Lind et al., 2021）。我们的缓存只保留最近的结果（Novák et al., 2016; '
    + 'Lind et al., 2021）。其余条目会重新计算（Lind et al., 2021）。', en));
  h.pdfPage(1, 'Draft of a conference paper', 'Earlier work stores every re-', 'sult (Nova´k et al., 2016; Lind et al., 2021). Our cache', 'keeps only recent results (Nova´k et al.,',
    '2016; Lind et al., 2021). The remaining entries are', 'recomputed (Lind et al., 2021).');
  assert.deepEqual(h.click('只保留', { both: true }),
    ['Our cache', 'keeps only recent results (Nova´k et al.,', '2016; Lind et al., 2021).']);
  assert.deepEqual(h.click('重新计算', { both: true }), ['The remaining entries are', 'recomputed (Lind et al., 2021).']);
  assert.deepEqual(h.click('entries', { both: true, root: h.original }), ['其余条目会重新计算（Lind et al., 2021）。']);
  assert.deepEqual(h.click('stores', { both: true, root: h.original }), ['早期工作保存每个结果（Novák et al., 2016; Lind et al., 2021）。']);
  assert.equal(h.click('Draft', { both: true, root: h.original }), null, 'a page header belongs to no sentence');
  assert.equal(h.click('没有', { both: true, root: h.el('div', 'x', '没有') }), null);
});

test('a sentence that runs over a page break lights on both pages', () => {
  const h = harness();
  const [first] = h.page(1, h.block('第一句说明缓存。第二句很长', 'The first sentence explains the cache. The second sentence is long'));
  const [second] = h.page(2, h.block('', 'and it ends on the next page. A third one follows.'));
  const weld = h.el('span', 'tp-weld', '，并在下一页结束。第三句随后出现。');
  weld.dataset.weldSrc = '2';
  first.firstChild.appendChild(weld);
  second.dataset.tpJoined = '1';
  h.pdfPage(1, 'The first sentence explains the cache. The', 'second sentence is long');
  h.pdfPage(2, 'and it ends on the next page. A third one', 'follows.');
  assert.deepEqual(h.click('第二句', { both: true }), ['The', 'second sentence is long', 'and it ends on the next page.']);
  assert.deepEqual(h.click('it ends', { both: true, root: h.original }), ['第二句很长，并在下一页结束。']);
  assert.deepEqual(h.click('随后', { both: true }), ['A third one', 'follows.']);
  assert.deepEqual(h.click('第二句'), ['The second sentence is long', 'and it ends on the next page.'], 'the Chinese between the halves stays dark');
});

test('beside the PDF, neither another column, a line number nor an earlier copy of the sentence lights up', () => {
  const h = harness();
  const same = 'The same protocol was used for every single measurement.';
  h.page(1,
    h.block('每次测量都采用同一流程。左栏在这里继续说明仪器。', `${same} The left column goes on about the instrument here.`),
    h.block('中间一段说明样品如何制备。', 'A paragraph between them explains how all of the samples were prepared, stored, labelled and shipped to us.'),
    h.block('所有测量均沿用该流程。右栏则讨论误差。', `${same} The right column discusses the errors instead.`));
  h.pdfPage(1, same, 'The left column goes on', '012', 'Caption of a drawing in the right column', 'about the instrument here.',
    'A paragraph between them explains how all of the samples', 'were prepared, stored, labelled and shipped to us.', `${same} `, 'The right column discusses the errors instead.');
  assert.deepEqual(h.click('左栏', { both: true }), ['The left column goes on', 'about the instrument here.']);
  const spans = h.pdf.get(1);
  const litSpan = () => spans.indexOf([...h.lit.get('tpflash')][0].from.node.parentNode);
  h.click('每次测量', { both: true });
  assert.equal(litSpan(), 0);
  h.click('所有测量', { both: true });
  assert.equal(litSpan(), 7, 'the second copy belongs to the second paragraph');
  assert.deepEqual(h.click(`${same} `, { both: true, root: h.original }), ['所有测量均沿用该流程。']);
});

test('a page whose text layer is not built yet lights as soon as it is, unless something else happens first', () => {
  const h = harness();
  h.page(1, h.block('缓存保存结果。', 'The cache keeps the results.'));
  assert.equal(h.click('缓存', { both: true }), null);
  h.timers.advance(250);
  h.pdfPage(1, 'The cache keeps the results.');
  h.timers.advance(100);
  assert.deepEqual([...h.lit.get('tpflash')].map(String), ['The cache keeps the results.']);
  h.pdf.clear();
  h.click('缓存', { both: true });
  h.link.clear();
  h.pdfPage(1, 'The cache keeps the results.');
  h.timers.advance(5000);
  assert.equal(h.lit.size, 0);
});

test('items of a list in a text document pair one to one', () => {
  const h = harness();
  const list = (...items) => h.el('ul', '', ...items.map((text) => h.el('li', '', text)));
  const unit = h.el('div', 'tp-unit', h.el('div', 'tp-src', list('Measure the initial error', 'Measure the final error')),
    h.el('div', 'tp-zh', list('测量初始误差', '测量最终误差')));
  h.flow.appendChild(unit);
  assert.deepEqual(h.click('最终'), ['Measure the final error']);
  assert.deepEqual(h.click('initial'), ['测量初始误差']);
});

test('a page full of repeated wording answers at once', () => {
  const h = harness();
  const line = (i) => `Model result ${i} Sample level M`;
  const lines = Array.from({ length: 220 }, (_, i) => line(i));
  h.page(1, h.block(lines.map((_, i) => `第 ${i} 项模型结果。`).join(''), lines.map((l) => `${l}.`).join(' ')));
  h.pdfPage(1, ...lines);
  const start = performance.now();
  h.click('第 100 项', { both: true });
  assert.ok(performance.now() - start < 400, `${Math.round(performance.now() - start)} ms`);
});
