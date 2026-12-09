import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createMarkdownDom } from '../shared/md-dom.js';
import { cacheKey, createTranslationCacheClient, hashText, packEnv } from '../translate/cache.js';
import { applyMarkToFlow, readFlowMark, syncPdfParagraphs } from '../translate/anchor.js';
import { createTranslationStream } from '../translate/stream-view.js';
import { checkableProse } from '../translate/prose.js';
import {
  canonS1, checkPageProse, composePage, foldCont, needOverfill, pairUp, parseEnBlocks, parseZhBlocks, referenceMask,
  replaceDupeHead, seamAfter, splitRatio, stripSeams, trimOverlap, wordSplit, zhStream,
} from '../translate/stages.js';
import {
  decideColumns, detectColumns, extractPage, pageTailFromTc, pageTextFromTc, rawItems, referenceLines,
} from '../translate/pdf-extract.js';
import { buildPdfUnits, extractMarkdown, extractText, probeSource, sourceKindFor, translatable } from '../translate/units.js';
import { QUEUE_LIMITS, createTranslationQueue, unitCacheKey } from '../translate/queue.js';
import { WINDOW_RADIUS, createWindowThrottle, planWindow } from '../translate/window.js';
import { mountTranslateView } from '../views/translate-view.js';
import {
  createFakeDocument, createFakeStorage, createFakeTimers, findAll, jsonResponse, tick,
} from './helpers/fake-dom.mjs';

const settle = async (n = 12) => { for (let i = 0; i < n; i++) await tick(); };
const ZH = '这是一段足够长的中文译文，用来验证沉浸式翻译的逐块渲染与缓存行为是否与原实现一致。';
const english = (seed) => `${seed} sentence explains the method in plain English prose with many words so the echo check applies to it.`;

// ── fakes ──────────────────────────────────────────────────────────────────────────────────────
function fakeServer({ translate = () => jsonResponse({ results: [] }), hold = null } = {}) {
  const calls = [];
  const store = new Map();
  const api = createApiClient({ fetchImpl: async (path, init) => {
    const body = JSON.parse(init.body);
    calls.push({ path, body });
    if (hold) await hold(path, body);
    if (path === '/api/tr/cache') {
      if (body.get) return jsonResponse({ hits: Object.fromEntries(body.get.filter((k) => store.has(k)).map((k) => [k, store.get(k)])) });
      if (body.put) { for (const it of body.put) store.set(it.k, it.v); return jsonResponse({ ok: true }); }
      if (body.purge) { for (const k of body.purge.keys) store.delete(k); return jsonResponse({ ok: true, dropped: body.purge.keys.length }); }
      if (body.reconcile) return jsonResponse({ ok: true, dropped: 0 });
    }
    return translate(body, calls);
  } });
  const of = (path) => calls.filter((c) => c.path === path).map((c) => c.body);
  return { api, calls, store, translateBodies: () => of('/api/translate'), cacheBodies: () => of('/api/tr/cache') };
}

const s2Reply = (body, fn = () => ZH) => jsonResponse({ results: [{ ok: true,
  text: body.blocks.map((b, i) => `@@${i + 1}\n${fn(b, i)}`).join('\n') }] });

function pageUnit(page, en = null) {
  return { kind: 'page', page, text: `page ${page} text layer`, prevTail: '', ckey: `p${page}:x:y:page ${page}`, en: en ?? '',
    body: async () => ({ image: 'QUJD', mime: 'image/jpeg', textlayer: `page ${page} text layer`, prev_tail: '', target: 'zh-Hans' }) };
}

function textItem(str, x, y, { h = 10, w = str.length * 5, eol = false } = {}) {
  return { str, transform: [1, 0, 0, h, x, y], width: w, height: h, hasEOL: eol };
}

function fakePdf(pageItems, fingerprint = 'fp-doc') {
  return {
    numPages: pageItems.length,
    fingerprints: [fingerprint],
    getPage: async (n) => ({
      getViewport: ({ scale }) => ({ width: 600 * scale, height: 800 * scale }),
      getTextContent: async () => ({ items: pageItems[n - 1] }),
      render: () => ({ promise: Promise.resolve() }),
    }),
  };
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

const byClass = (root, cls) => findAll(root, (n) => n.classList?.contains?.(cls));
const noInnerHtml = (root) => findAll(root, (n) => (n.innerHTMLWrites ?? 0) > 0).length === 0;

test('translation sources never assign HTML strings, fetch remote URLs or import other optional bundles', () => {
  const files = ['anchor', 'cache', 'pdf-extract', 'pipeline', 'prose', 'queue', 'stages', 'stream-view', 'units', 'window']
    .map((name) => new URL(`../translate/${name}.js`, import.meta.url)).concat(new URL('../views/translate-view.js', import.meta.url));
  const forbidden = /\.(?:innerHTML|outerHTML)\s*=|insertAdjacentHTML|https?:\/\/|from '\.\.\/(?:explainer|control-panel|voice)\//;
  assert.match("el.innerHTML = '<b>x</b>'", forbidden, 'negative control: the scan matches an HTML assignment');
  for (const file of files) assert.doesNotMatch(readFileSync(file, 'utf8'), forbidden, file.pathname);
});

// ── cache keys and envelopes ───────────────────────────────────────────────────────────────────
test('cache keys hash content with the legacy cyrb53 vectors and never collide by position', () => {
  assert.deepEqual(['', 'a', 'Hello world', 'p3:abc:def:Some page text'].map(hashText),
    ['wvjl67o803', '262p94epp1d', 'yekku5o2mw', '2cj8hrhhqzg']);
  assert.equal(cacheKey('Hello world'), 'tp:5:zh-Hans:im-model:yekku5o2mw');
  // Same position in two different documents: the old `p-N` scheme collides, content keys do not.
  const docA = extractText(`${english('First')}\n\n${english('Second')}`);
  const docB = extractText(`${english('Other')}\n\n${english('Second')}`);
  const positional = (units) => units.map((_, i) => `p-${i + 1}`);
  assert.equal(positional(docA)[0], positional(docB)[0], 'negative control: positional keys collide');
  assert.notEqual(unitCacheKey(docA[0]), unitCacheKey(docB[0]));
  assert.equal(unitCacheKey(docA[1]), unitCacheKey(docB[1]), 'identical paragraphs share one translation');
});

test('legacy cyrb53 parity probe (only with MP_PARITY_LEGACY_ROOT)', { skip: !process.env.MP_PARITY_LEGACY_ROOT }, () => {
  const src = readFileSync(join(process.env.MP_PARITY_LEGACY_ROOT, 'workspace/static/translate.js'), 'utf8');
  const start = src.indexOf('  function hash(s) {');
  const legacyHash = new Function(`${src.slice(start, src.indexOf('\n  }\n', start) + 4)}; return hash;`)();
  for (const s of ['', 'x', 'p12:a:b:text layer', '中文段落']) assert.equal(hashText(s), legacyHash(s));
});

test('local cache tier stores {z,t}, evicts the oldest quarter once on quota errors, then backs off', () => {
  const storage = createFakeStorage();
  let clock = 1000;
  let full = false;
  const setItem = storage.setItem;
  storage.setItem = (k, v) => { if (full && !storage.getItem(k)) throw new Error('QuotaExceeded'); setItem(k, v); };
  const cache = createTranslationCacheClient({ api: { postJson: async () => ({ ok: true }) }, storage, now: () => clock });
  for (let i = 0; i < 8; i++) { clock = 1000 + i; cache.setLocal(`tp:k${i}`, `v${i}`); }
  storage.setItem('other', 'untouched');
  assert.equal(storage.getItem('tp:k0'), '{"z":"v0","t":1000}');
  full = true;
  clock = 2000;
  // Eviction frees tp:k0 and tp:k1 (oldest 25%), then the retry still hits the quota stub.
  assert.equal(cache.setLocal('tp:new', 'x'), false);
  assert.equal(storage.getItem('tp:k0'), null);
  assert.equal(storage.getItem('tp:k1'), null);
  assert.equal(storage.getItem('tp:k2') !== null, true);
  assert.equal(storage.getItem('other'), 'untouched');
  clock = 3000;
  assert.equal(cache.setLocal('tp:new2', 'x'), false);
  assert.equal(storage.getItem('tp:k2') !== null, true, 'within 5 s the full scan is skipped');
  full = false;
  assert.equal(cache.setLocal('tp:new3', 'x'), true);
  assert.equal(cache.getLocal('tp:new3'), 'x');
  storage.setItem('tp:bad', '{not json');
  assert.equal(cache.getLocal('tp:bad'), null);
});

// ── stage parsing ──────────────────────────────────────────────────────────────────────────────
test('stage-1 blocks split only on anchored @@B lines; stage-2 blocks are keyed by id', () => {
  const s1 = 'Alpha\n@@B\n@@BETA stays inside\n@@B\n\n@@B\nGamma';
  assert.deepEqual(parseEnBlocks(s1), ['Alpha', '@@BETA stays inside', 'Gamma']);
  assert.equal('Alpha\n@@B\n@@BETA stays inside'.split(/@@B/m).length, 3, 'negative control: an unanchored split over-counts');
  const zh = parseZhBlocks('@@1\n甲\n@@3\n丙\n@@4\n\n@@12\n十二');
  assert.deepEqual([...zh], [[1, '甲'], [3, '丙'], [12, '十二']]);
  assert.equal(zhStream(zh), '@@1\n甲\n@@3\n丙\n@@12\n十二');
  assert.equal(canonS1('a\n@@EQ-CONT\n@@B\n@@12\nb'), 'a\n[[EQ-CONT]]\n@@B\n@@12\nb');
});

test('foldCont joins short page continuations and math-interrupted sentences; pairUp restores the order', () => {
  const unfinished = 'The two conditional expectations defined in the previous section are combined as';
  const blocks = ['[[PAGE-CONT]] scenarios.', '## Method', unfinished, '$$a+b=c$$', 'where c is the total.', '| a | b |\n|---|---|'];
  const { send, plan } = foldCont(blocks);
  assert.deepEqual(send, ['scenarios. ## Method', `${unfinished}\n\n$$a+b=c$$\n\nwhere c is the total.`, blocks[5]]);
  assert.deepEqual(plan.map((p) => p.kind), ['join', 'join', 'plain']);
  assert.deepEqual(plan[1].eq, [3]);
  const zhMap = new Map([[1, '场景。'], [2, '两个条件期望合并为\n\n$$a + b = c$$\n\n其中 c 为总数。'], [3, '| 甲 |']]);
  const paired = pairUp(blocks, plan, zhMap);
  assert.equal(paired.zh[2], '两个条件期望合并为\n\n$$a+b=c$$\n\n其中 c 为总数。', 'formula restored from the English source');
  assert.deepEqual([paired.zh[1], paired.zh[3], paired.zh[4]], ['', '', '']);
  // Formula count mismatch: the sentence is split by ratio around the formula instead.
  const mismatch = pairUp(blocks, plan, new Map([[2, '两个条件期望合并为一个整体，其中 c 为总数，这句话足够长。']]));
  assert.match(mismatch.zh[2], /\$\$a\+b=c\$\$/);
  const table = foldCont(['A long unfinished sentence that is interrupted by a table and keeps', '| x |', 'going here.']);
  assert.deepEqual(table.plan[0].mid, [1]);
  assert.equal(table.send[0], 'A long unfinished sentence that is interrupted by a table and keeps going here.');
});

test('seam and overfill gates refuse finished blocks and interrupter heads', () => {
  const open = 'This sentence runs over the page break and does not end within this block';
  assert.equal(seamAfter(open), true);
  assert.equal(seamAfter(`${open}.`), false);
  assert.equal(seamAfter('# Heading without punctuation that is quite long indeed for sure'), false);
  assert.equal(needOverfill(open, 'continues on the next page.'), true);
  assert.equal(needOverfill(open, '[[FIGURE]] Figure 2: EMNIST samples.'), false);
  assert.equal(needOverfill(`${open}.`, 'continues on the next page.'), false);
});

test('reference section mask inherits across pages and ends at the next section', () => {
  const p1 = { kind: 'page', page: 1, text: 'Intro\n7 References\n[1] A. Author. A paper. 2020.' };
  const p2 = { kind: 'page', page: 2, text: '[2] B. Author. Another paper with a long title. 2021.\nA Appendix Details\nMore text.' };
  const pages = [p1, p2];
  const keep = referenceMask(pages, p2, ['[2] B. Author. Another paper with a long title. 2021.', '# A Appendix Details', 'More text.']);
  assert.deepEqual([...keep], [0]);
  assert.deepEqual([...referenceMask(pages, p1, ['Intro', '# References', '[1] A. Author. A paper. 2020.'])], [1, 2]);
});

test('per-block prose check finds echoed and missing blocks, never the reference section', () => {
  const blocks = [english('First'), english('Second'), '# Short heading'];
  const u = { kind: 'page', page: 1, text: '' };
  const restored = new Map([[1, ZH], [2, english('Second')]]);
  const check = checkPageProse([u], u, blocks, restored, []);
  assert.deepEqual(check.miss, [2]);
  assert.deepEqual(check.echoed, [2]);
  assert.equal(check.allMissed, false);
  assert.equal(checkableProse(english('Second'), english('Second')).echoed, true, 'negative control: the fixture is a real echo');
  assert.equal(checkPageProse([u], u, blocks, new Map([[2, ZH]]), []).echoed.length, 0, 'missing is not echoed');
  assert.equal(checkPageProse([u], u, blocks, new Map(), []).allMissed, true);
});

test('cross-page sentence: the overfill is trimmed at the sentence end and its back half replaces the next head', () => {
  const ovText = 'conditional expectations are equal. Then more text follows on the next page here';
  const prev = { kind: 'page', page: 1, ovLen: ovText.length + 1, ovText };
  const merged = [{ en: 'We now show that the two', md: '我们现在证明这两个条件期望是相等的。随后下一页还有更多内容在这里出现。' }];
  assert.equal(trimOverlap(prev, merged), true);
  assert.equal(merged[0].md + prev.ovSplit, '我们现在证明这两个条件期望是相等的。');
  assert.ok(prev.ovSplit.length > 0);
  const cur = { kind: 'page', page: 2, cont: true, contIdx: 0 };
  const curMerged = [{ en: 'expectations are equal. Next.', md: '期望是相等的。下一句话。' }];
  assert.equal(replaceDupeHead(cur, curMerged, prev), true);
  assert.equal(curMerged[0].md, `${prev.ovSplit}下一句话。`);
  // A drifted overfill length must never cut (dropping text is worse than duplication).
  const drift = { kind: 'page', page: 1, ovLen: 5, ovText };
  const kept = [{ en: 'x', md: '原样保留。' }];
  assert.equal(trimOverlap(drift, kept), false);
  assert.equal(kept[0].md, '原样保留。');
});

test('ratio and word splits respect banned spans', () => {
  assert.deepEqual(splitRatio('第一句话。第二句话。第三句话。', 1, 2), ['第一句话。', '第二句话。第三句话。']);
  assert.deepEqual(splitRatio('$$a+b$$', 1, 1), ['$$a+b$$', '']);
  const ws = wordSplit('我们提出一种新的方法 $x+y$ 来解决问题', 1, 1);
  assert.ok(ws && !ws[0].endsWith('$x') && ws.join('').replace(/\s/g, '') === '我们提出一种新的方法$x+y$来解决问题');
});

test('stripSeams removes markers from both languages and only PAGE-CONT marks a continuation', () => {
  const merged = [{ en: '[[FIGURE]] Figure 1', md: '[[图]] 图 1' }, { en: '[[PAGE-CONT]] tail words', md: '[续前页] 尾部' }];
  const seam = stripSeams(merged);
  assert.deepEqual(seam, { cont: true, contIdx: 1 });
  assert.equal(merged[1].en, 'tail words');
  assert.equal(merged[1].md, '尾部');
  assert.equal(merged[0].md, '[[图]] 图 1', 'figure markers are not seam markers');
  assert.deepEqual(stripSeams([{ en: 'a [[EQ-CONT]]', md: '甲' }]), { cont: false, contIdx: -1 });
});

// ── PDF extraction ─────────────────────────────────────────────────────────────────────────────
test('text layer: stage-1 page text, body tail without footnotes, reference lines, line-number filter', () => {
  const tc = { items: [
    textItem('Body line one of the page', 100, 700), textItem(' continues', 230, 700, { eol: true }),
    textItem('Body line two ends the paragraph here.', 100, 686, { eol: true }),
    textItem('Footnote text in a smaller font size here', 100, 100, { h: 8, eol: true }),
    textItem('123', 40, 650),
  ] };
  assert.equal(pageTextFromTc(tc), 'Body line one of the page continues\nBody line two ends the paragraph here.\nFootnote text in a smaller font size here\n123');
  assert.equal(pageTailFromTc(tc), 'Body line one of the page continues Body line two ends the paragraph here.');
  assert.equal(referenceLines(tc).split('\n')[0], 'Body line one of the page  continues');
  assert.equal(rawItems(tc).some((i) => i.s === '123'), false);
});

test('column voting is document wide and asset bands cover text-free vertical spans', () => {
  const twoCol = [];
  for (let r = 0; r < 24; r++) {
    twoCol.push(textItem('Left column words here', 50, 750 - r * 12, { w: 200 }));
    twoCol.push(textItem('Right column words here', 330, 746 - r * 12, { w: 200 }));
  }
  const vote = detectColumns(rawItems({ items: twoCol }), 600);
  assert.ok(vote && vote.g >= 250 && vote.g <= 330);
  assert.equal(decideColumns([vote, vote, null]).g, vote.g);
  assert.equal(decideColumns([vote, null, null]), null);
  const items = [];
  for (let r = 0; r < 10; r++) items.push(textItem('Body text line with enough letters', 60, 760 - r * 12, { w: 480 }));
  for (let r = 0; r < 10; r++) items.push(textItem('Body text line with enough letters', 60, 360 - r * 12, { w: 480 }));
  const assets = extractPage({ items }, { width: 600, height: 800 }, 3, null);
  assert.equal(assets.length, 1);
  assert.equal(assets[0].kind, 'asset');
  assert.equal(assets[0].page, 3);
  assert.ok(assets[0].top > 5 && assets[0].height > 20);
});

test('PDF page units: content keys with neighbour hashes, image-only pages keyed by fingerprint, stage-1 body', async () => {
  const pdf = fakePdf([[textItem('First page body text.', 50, 700, { eol: true })], [], [textItem('Third page body.', 50, 700)]]);
  const units = await buildPdfUnits({ pdfDoc: pdf, rel: 'paper.pdf', pageImage: async (pn) => `IMG${pn}` });
  const pages = units.filter((u) => u.kind === 'page');
  assert.equal(pages.length, 3);
  assert.equal(pages[0].ckey, `p1:${hashText('')}:${hashText('')}:First page body text.`);
  assert.equal(pages[1].ckey, `p2:${hashText('First page body text.')}:${hashText('Third page body.')}:[image-only:fp-doc]`);
  assert.deepEqual(await pages[2].body(), { image: 'IMG3', mime: 'image/jpeg', textlayer: 'Third page body.', prev_tail: '', target: 'zh-Hans' });
  let current = true;
  const superseded = buildPdfUnits({ pdfDoc: pdf, isCurrent: () => current, pageImage: async () => null });
  current = false;
  assert.equal(await superseded, null);
});

// ── PDF paragraph anchors ─────────────────────────────────────────────────────────────────────
function rect(top, height, width = 300) {
  return { top, bottom: top + height, height, width };
}

function layOut(node, box, top, height, width) {
  node.getBoundingClientRect = () => rect(box.getBoundingClientRect().top + top - box.scrollTop, height, width);
  return node;
}

async function paragraphHarness(pageItems, { cropped = false } = {}) {
  const doc = createFakeDocument();
  const stream = createTranslationStream({ document: doc, pages: () => units });
  const { flow } = stream;
  const original = doc.createElement('div');
  doc.body.append(stream.root, original);
  flow.clientHeight = 200;
  original.clientHeight = 300;
  flow.getBoundingClientRect = () => rect(110, flow.clientHeight);
  original.getBoundingClientRect = () => rect(40, original.clientHeight);
  const textByPage = new Map();
  const units = (await buildPdfUnits({ pdfDoc: fakePdf(pageItems), tcByPage: textByPage })).filter((u) => u.kind === 'page');
  stream.render(units, { srcKind: 'pdf' });
  const pages = new Map();
  for (const [i, u] of units.entries()) {
    const top = i * 950;
    const page = layOut(doc.createElement('div'), original, top, cropped ? 680 : 800, cropped ? 480 : 600);
    const inner = layOut(doc.createElement('div'), original, top - (cropped ? 60 : 0), 800, 600);
    inner.className = 'pdfin';
    page.appendChild(inner);
    original.appendChild(page);
    pages.set(u.page, page);
    const unitTop = 100 + i * 700;
    layOut(u.el, flow, unitTop, 650);
    Object.assign(u.el, { offsetTop: unitTop, offsetHeight: 650 });
  }
  const paint = (u, en) => stream.paintPage(u, { ok: true, en: en.join('\n@@B\n'),
    zh: en.map((_, i) => `@@${i + 1}\n${ZH}`).join('\n') });
  const pdfView = {
    pageElement: (n) => pages.get(n),
    pageAtAnchor: (box) => ({ page: Math.min(units.length, 1 + Math.floor((box.scrollTop + box.clientHeight * 0.35) / 950)) }),
  };
  return { stream, flow, original, units, paint, sync: (from, text = textByPage) =>
    syncPdfParagraphs({ units, flow, original, pdfView, textByPage: text, from }) };
}

test('PDF paragraph sync interpolates both ways using text coordinates, ignores column resets and falls back outside the anchors', async () => {
  const paras = ['First affinity interpolation starts in this paragraph.', 'Second starts after a wide figure above it.',
    'Third wraps back to the other column.', 'Fourth paragraph is a distinct endpoint.'];
  const h = await paragraphHarness([[
    textItem('012', 33, 750), textItem('First aﬃnity inter-', 100, 590), textItem('polation starts in this paragraph.', 100, 570),
    textItem(paras[1], 100, 330), textItem(paras[2], 400, 460), textItem(paras[3], 400, 120),
  ]], { cropped: true });
  h.paint(h.units[0], paras);
  byClass(h.units[0].el, 'tp-blk').forEach((blk, i) => layOut(blk, h.flow, [180, 440, 550, 700][i], 45));
  // The first two raw headlines are at 140 and 400 after the crop, while flow is at 180 and 440.
  h.original.scrollTop = 270 - 105;
  assert.equal(h.sync('original'), true);
  assert.equal(h.flow.scrollTop, 310 - 70);
  assert.equal(h.original.scrollTop, 270 - 105, 'the driving side is untouched');
  h.original.scrollTop = 0;
  assert.equal(h.sync(h.flow), true);
  assert.equal(h.original.scrollTop, 270 - 105);
  // The third block's y reverses; interpolation uses blocks two and four, not the backtracking point.
  h.flow.scrollTop = 570 - 70;
  assert.equal(h.sync('flow'), true);
  assert.equal(h.original.scrollTop, 505 - 105);
  h.flow.scrollTop = 0;
  assert.equal(h.sync('flow'), false);
  assert.equal(h.original.scrollTop, 505 - 105, 'an unbracketed reading line must not scroll either pane');
  assert.equal(h.sync('original', new Map()), false, 'a missing text layer falls back without writing');
});

test('PDF alignment and marks use the welded continuation where it renders on the previous page', async () => {
  const prev = 'We begin the preceding paragraph with distinct content for this fixture.';
  const cont = 'This is the continuation that starts the next PDF page but reads at the end of the preceding translation.';
  const next = 'The paragraph after the seam remains on the second page.';
  const h = await paragraphHarness([
    [textItem(prev, 100, 590)], [textItem(cont, 100, 730), textItem(next, 100, 390)],
  ]);
  h.paint(h.units[0], [prev]);
  h.paint(h.units[1], [`[[PAGE-CONT]] ${cont}`, next]);
  const [first] = byClass(h.units[0].el, 'tp-blk');
  const [oldHead, later] = byClass(h.units[1].el, 'tp-blk');
  const [weld] = byClass(first, 'tp-weld');
  assert.equal(weld?.dataset.weldSrc, '2', 'the fixture must go through the actual cross-page weld');
  layOut(first, h.flow, 200, 380);
  layOut(weld, h.flow, 430, 50);
  weld.getClientRects = () => [rect(weld.getBoundingClientRect().top + 10, 20)];
  layOut(oldHead, h.flow, 855, 85);
  layOut(later, h.flow, 1000, 90);
  h.original.scrollTop = 1010 - 105;
  assert.equal(h.sync('original'), true);
  assert.equal(h.flow.scrollTop, 440 - 70, 'the seam belongs to the first line of the welded span, not its source block');
  h.original.scrollTop = 0;
  assert.equal(h.sync('flow'), true);
  assert.equal(h.original.scrollTop, 1010 - 105);

  h.flow.scrollTop = 460 - 70;
  const mark = readFlowMark(h.units, h.flow, 'pdf');
  assert.equal(mark.sig, prev.slice(0, 40), 'the legacy signature still belongs to the displayed page');
  assert.equal(mark.paragraph.page, 2, 'the exact anchor belongs to the continuation source page');
  assert.equal(mark.paragraph.rel, 0.5);
  layOut(weld, h.flow, 490, 130);
  assert.equal(applyMarkToFlow(h.units, h.flow, mark), true);
  assert.equal(h.flow.scrollTop, 560 - 70, 'restoring the same mark measures live weld geometry');
});

test('PDF reload restores the source paragraph after repagination and retains legacy page marks', async () => {
  const p = 'The introduction has a stable page signature but it is not the paragraph being read.';
  const target = 'The target paragraph remains while a new section moves it onto another page.';
  const h = await paragraphHarness([[textItem(p, 100, 700), textItem(target, 100, 500)]]);
  h.paint(h.units[0], [p, target]);
  const [introOld, targetOld] = byClass(h.units[0].el, 'tp-blk');
  layOut(introOld, h.flow, 140, 130);
  layOut(targetOld, h.flow, 360, 100);
  h.flow.scrollTop = 395 - 70;
  const mark = JSON.parse(JSON.stringify(readFlowMark(h.units, h.flow, 'pdf')));
  assert.equal(mark.sig, p.slice(0, 40));
  assert.equal(mark.paragraph.index, 1);
  assert.equal(mark.paragraph.rel, 0.35);

  const revised = await paragraphHarness([[textItem(p, 100, 700)], [textItem(target, 100, 700)]]);
  revised.paint(revised.units[0], [p]);
  assert.equal(applyMarkToFlow(revised.units, revised.flow, mark, { exact: true }), false);
  assert.equal(revised.flow.scrollTop, 0, 'a provisional page match is not an exact restoration');
  assert.equal(applyMarkToFlow(revised.units, revised.flow, mark), true);
  assert.equal(revised.flow.scrollTop, 395 - 70, 'the caller can place the page provisionally to start painting');
  revised.paint(revised.units[1], ['A newly inserted heading', target]);
  const [, targetNew] = byClass(revised.units[1].el, 'tp-blk');
  layOut(targetNew, revised.flow, 1020, 200);
  assert.equal(applyMarkToFlow(revised.units, revised.flow, mark), true);
  assert.equal(revised.flow.scrollTop, 1020, 'the source signature outranks the old page signature and page number');
  const { paragraph, ...legacy } = mark;
  assert.equal(applyMarkToFlow(revised.units, revised.flow, legacy, { exact: true }), true);
  assert.equal(revised.flow.scrollTop, 395 - 70, 'old marks keep the in-unit ratio rather than guessing a paragraph');
  assert.equal(applyMarkToFlow(revised.units, revised.flow, { ...mark, sig: 'absent', paragraph: { ...paragraph, sig: 'absent' } }), false);
  assert.equal(revised.flow.scrollTop, 395 - 70, 'an unmatched mark does not move the reading position');
});

// ── unit sources ───────────────────────────────────────────────────────────────────────────────
test('text and Markdown units follow the legacy filters; source kind is chosen by extension', () => {
  const text = ['```js', 'const code = 1;', '```', '', english('Kept'), '', '    indented code block line', '', '| a | b |\n| 1 | 2 |', '', '已经是中文的段落不需要再翻译了，这里有很多中文字符。'].join('\n');
  assert.deepEqual(extractText(text).map((u) => u.text), [english('Kept')]);
  assert.equal(translatable('吾輩は猫である。名前はまだ無い。どこで生れたか'), true);
  const md = createMarkdownDom({ document: createFakeDocument(), markdownIt: null });
  const fakeBlocks = { blocksAndRefs: () => ({ refs: { x: 1 }, blocks: [
    { type: 'heading_open', src: '# Results' }, { type: 'paragraph_open', src: english('Para') }, { type: 'fence', src: '```\ncode\n```' },
    { type: 'paragraph_open', src: '![plot](img/a.png)' }, { type: 'html_block', src: '<div>raw</div>' },
  ] }) };
  const { units, refs } = extractMarkdown('ignored', { markdownDom: fakeBlocks });
  assert.deepEqual(units.map((u) => u.kind), ['tex', 'tex', 'raw', 'fig', 'raw']);
  assert.equal(units[1].ckey, `md:${english('Para')}`);
  assert.deepEqual(refs, { x: 1 });
  assert.equal(typeof md.blocksAndRefs, 'function');
  assert.equal(sourceKindFor({ kind: 'text', rel: 'a/b.md', text: '' }), 'md');
  assert.equal(sourceKindFor({ kind: 'text', rel: 'a/b.tex', text: '' }), 'tex');
  assert.equal(sourceKindFor({ kind: 'pdf', rel: 'a.pdf' }), 'pdf');
  assert.equal(sourceKindFor({ kind: 'image', rel: 'a.png' }), null);
  assert.deepEqual(probeSource('text', { text: '中文' }), { ok: false, reason: '此文件没有可翻译的内容' });
  assert.deepEqual(probeSource('tex', { text: english('x') }), { ok: false, reason: '不支持翻译' });
  assert.deepEqual(probeSource('tex', {}, { unitSources: { tex: { probe: () => ({ ok: true }) } } }), { ok: true });
});

// ── queue ──────────────────────────────────────────────────────────────────────────────────────
function queueHarness(server, { mode = 'page', pages = [], src = 'paper.pdf', storage = createFakeStorage() } = {}) {
  const done = [];
  const cache = createTranslationCacheClient({ api: server.api, storage });
  const queue = createTranslationQueue({ api: server.api, cache, mode, pages: () => pages, src: () => src,
    onDone: (u, res) => done.push({ u, res }) });
  return { queue, cache, done, storage };
}

test('page job: stage 1 then stage 2 with the legacy bodies; envelope written stage-1-only then complete', async () => {
  const s1 = `# Introduction\n@@B\n${english('Alpha')}`;
  const server = fakeServer({ translate: (body) => (body.stage === 1
    ? jsonResponse({ results: [{ ok: true, text: s1 }] }) : s2Reply(body)) });
  const u = pageUnit(1);
  const { queue, done } = queueHarness(server, { pages: [u] });
  queue.add([u]);
  await settle();
  const bodies = server.translateBodies();
  assert.deepEqual(bodies[0], { image: 'QUJD', mime: 'image/jpeg', textlayer: 'page 1 text layer', prev_tail: '', target: 'zh-Hans', stage: 1 });
  assert.deepEqual(bodies[1], { stage: 2, blocks: ['# Introduction', english('Alpha')], target: 'zh-Hans', ctx_before: '', ctx_after: '' });
  const [get, put1, put2] = server.cacheBodies();
  assert.deepEqual(get, { get: [unitCacheKey(u)], src: 'paper.pdf' });
  assert.equal(JSON.parse(put1.put[0].v).zh, '');
  assert.equal(put1.put[0].src, 'paper.pdf');
  assert.equal(JSON.parse(put2.put[0].v).zh, `@@1\n${ZH}\n@@2\n${ZH}`);
  assert.equal(done.length, 1);
  assert.deepEqual(done[0].res, { ok: true, en: s1, zh: `@@1\n${ZH}\n@@2\n${ZH}` });
});

test('page job: an echoed block is retried once alone, and a persistent echo is never cached', async () => {
  const s1 = `${english('Alpha')}\n@@B\n${english('Beta')}`;
  let echoTimes = 1;
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) return jsonResponse({ results: [{ ok: true, text: s1 }] });
    return s2Reply(body, (b) => (b.startsWith('Beta') && echoTimes-- > 0 ? b : ZH));
  } });
  const u = pageUnit(1);
  const { queue, done } = queueHarness(server, { pages: [u] });
  queue.add([u]);
  await settle();
  const s2 = server.translateBodies().filter((b) => b.stage === 2);
  assert.deepEqual(s2.map((b) => b.blocks.length), [2, 1]);
  assert.equal(s2[1].blocks[0], english('Beta'));
  assert.equal(done[0].res.zh, `@@1\n${ZH}\n@@2\n${ZH}`);

  echoTimes = 2;
  const server2 = fakeServer({ translate: (body) => (body.stage === 1 ? jsonResponse({ results: [{ ok: true, text: s1 }] })
    : s2Reply(body, (b) => (b.startsWith('Beta') && echoTimes-- > 0 ? b : ZH))) });
  const u2 = pageUnit(1);
  const h2 = queueHarness(server2, { pages: [u2] });
  h2.queue.add([u2]);
  await settle();
  assert.equal(h2.done[0].res.zh, `@@1\n${ZH}`, 'the echoed block is dropped before writing');
  const stored = JSON.parse(server2.store.get(unitCacheKey(u2)));
  assert.equal(stored.zh.includes('Beta'), false);
});

test('page job: all blocks echoed fails as untranslated with English kept; bad protocol is never cached', async () => {
  const s1 = `${english('Alpha')}\n@@B\n${english('Beta')}`;
  const server = fakeServer({ translate: (body) => (body.stage === 1 ? jsonResponse({ results: [{ ok: true, text: s1 }] })
    : s2Reply(body, (b) => b)) });
  const u = pageUnit(1);
  const h = queueHarness(server, { pages: [u] });
  h.queue.add([u]);
  await settle();
  assert.deepEqual(h.done[0].res, { ok: false, stage: 2, error: 'untranslated', en: s1 });
  assert.equal(JSON.parse(server.store.get(unitCacheKey(u))).zh, '', 'stage 1 stays cached for a stage-2-only retry');

  const bad = fakeServer({ translate: () => jsonResponse({ results: [{ ok: true, text: '@@EN\nEnglish\n@@ZH\n中文\n@@END' }] }) });
  const ub = pageUnit(1);
  const hb = queueHarness(bad, { pages: [ub] });
  hb.queue.add([ub]);
  await settle();
  assert.deepEqual(hb.done[0].res, { ok: false, stage: 1, error: 'bad_protocol' });
  assert.equal(bad.cacheBodies().some((b) => b.put), false);
});

test('stage-2 output is taken by id only (CTX and extra blocks ignored); a server prose_echo fails stage 2', async () => {
  const s1 = english('Alpha');
  const leaky = `@@CTX-BEFORE\nLeaked context before\n\n@@1\n${ZH}\n@@2\nExtra leaked block\n@@CTX-AFTER\nLeaked after`;
  const server = fakeServer({ translate: (body) => jsonResponse({ results: [{ ok: true, text: body.stage === 1 ? `${s1}\n@@B\n` : leaky }] }) });
  const u = pageUnit(1);
  const h = queueHarness(server, { pages: [u] });
  h.queue.add([u]);
  await settle();
  assert.equal(h.done[0].res.zh, leaky, 'the normal path keeps the stage-2 protocol text byte for byte');
  const painted = composePage([u], u, h.done[0].res);
  assert.deepEqual(painted.merged.map((b) => b.md), [ZH]);
  assert.doesNotMatch(painted.merged[0].md, /@@|Leaked|Extra/);

  const echo = fakeServer({ translate: (body) => jsonResponse({ results: [body.stage === 1
    ? { ok: true, text: `${s1}\n@@B\n` } : { ok: false, error: 'prose_echo', echoed_blocks: [1] }] }) });
  const ue = pageUnit(1);
  const he = queueHarness(echo, { pages: [ue] });
  he.queue.add([ue]);
  await settle();
  assert.deepEqual(he.done[0].res, { ok: false, stage: 2, error: 'prose_echo', en: `${s1}\n@@B\n` });
  assert.equal(JSON.parse(echo.store.get(unitCacheKey(ue))).zh, '');
});

test('cache hits: complete envelopes paint with zero translate calls; stage-1-only hits run stage 2 only', async () => {
  const s1 = `${english('Alpha')}\n@@B\n${english('Beta')}`;
  const server = fakeServer({ translate: (body) => s2Reply(body) });
  const full = pageUnit(1);
  const half = pageUnit(2);
  const h = queueHarness(server, { pages: [full, half] });
  h.storage.setItem(unitCacheKey(full), JSON.stringify({ z: packEnv({ en: s1, zh: `@@1\n${ZH}\n@@2\n${ZH}` }), t: 1 }));
  server.store.set(unitCacheKey(half), packEnv({ en: s1 }));
  h.queue.add([full, half]);
  await settle();
  assert.equal(full.hit, true);
  assert.deepEqual(server.translateBodies().map((b) => b.stage), [2]);
  assert.equal(h.storage.getItem(unitCacheKey(half)) !== null, true, 'server hit backfills the local tier');
  assert.deepEqual(h.done.map((d) => d.u.page).sort(), [1, 2]);
});

test('text jobs batch 8 paragraphs, keep 3 requests in flight, and a 503 marks the queue dead once', async () => {
  const gates = [];
  let live = 0;
  let peak = 0;
  const server = fakeServer({ translate: async (body) => {
    live++;
    peak = Math.max(peak, live);
    await new Promise((resolve) => gates.push(resolve));
    live--;
    return jsonResponse({ results: body.texts.map((t) => ({ ok: true, text: `译${t.length}` })) });
  } });
  const units = Array.from({ length: 30 }, (_, i) => ({ kind: 'flow', text: english(`P${i}`), ckey: english(`P${i}`) }));
  const h = queueHarness(server, { mode: 'text', src: 'a.txt' });
  h.queue.add(units);
  await settle();
  assert.equal(peak, QUEUE_LIMITS.textConcurrency);
  while (gates.length) { gates.shift()(); await settle(4); }
  await settle();
  assert.deepEqual(server.translateBodies().map((b) => b.texts.length), [8, 8, 8, 6]);
  assert.equal(server.translateBodies()[0].target, 'zh-Hans');
  assert.equal(h.done.length, 30);
  assert.equal(server.cacheBodies().filter((b) => b.put).length, 30);

  const down = fakeServer({ translate: () => jsonResponse({ error: 'upstream_unreachable' }, 503) });
  const hd = queueHarness(down, { mode: 'text', src: 'a.txt' });
  hd.queue.add(units.slice(0, 20).map((u) => ({ ...u, enqueued: false })));
  await settle();
  assert.equal(hd.queue.dead, true);
  assert.equal(down.translateBodies().length <= QUEUE_LIMITS.textConcurrency, true);
  assert.equal(hd.done.every((d) => d.res.error === 'unreachable'), true);
});

// ── sliding window ─────────────────────────────────────────────────────────────────────────────
test('window: +-15 paragraphs or +-2 pages around the anchor; drops only queued untranslated units', () => {
  const units = Array.from({ length: 40 }, (_, i) => ({ idx: i, page: 1, kind: 'flow', ckey: `k${i}`, enqueued: false }));
  units[2].enqueued = true;
  units[3].enqueued = true;
  units[3].zh = '已译';
  const plan = planWindow(units, 20, { pdf: false });
  assert.deepEqual([plan.want[0].idx, plan.want.at(-1).idx], [20 - WINDOW_RADIUS.text, 20 + WINDOW_RADIUS.text]);
  assert.deepEqual(plan.drop.map((u) => u.idx), [2]);
  const pdfUnits = Array.from({ length: 10 }, (_, i) => [{ page: i + 1, kind: 'page', ckey: `p${i}` }, { page: i + 1, kind: 'asset' }])
    .flat().map((u, idx) => ({ ...u, idx }));
  const pdfPlan = planWindow(pdfUnits, pdfUnits.findIndex((u) => u.page === 6), { pdf: true });
  assert.deepEqual(pdfPlan.want.map((u) => u.page), [4, 5, 6, 7, 8]);
});

test('window throttle runs once per 150 ms burst', () => {
  const timers = createFakeTimers();
  let runs = 0;
  const throttle = createWindowThrottle({ run: () => runs++, setTimer: timers.setTimeout, clearTimer: timers.clearTimeout });
  throttle.schedule();
  throttle.schedule();
  timers.advance(149);
  assert.equal(runs, 0);
  timers.advance(1);
  assert.equal(runs, 1);
  throttle.schedule();
  throttle.cancel();
  timers.advance(500);
  assert.equal(runs, 1);
});

// ── view (window.TP surface) ──────────────────────────────────────────────────────────────────
function mountView({ doc = createFakeDocument(), server, storage = createFakeStorage() } = {}) {
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const timers = createFakeTimers();
  const notices = [];
  const states = [];
  const view = mountTranslateView({ container, api: server.api, document: doc, window: null, storage,
    markdownDom: createMarkdownDom({ document: doc, markdownIt: null }), notify: (m) => notices.push(m),
    onStateChange: (s) => states.push(s), setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    requestFrame: (fn) => timers.setTimeout(fn, 16) });
  return { doc, container, timers, view, notices, states, storage };
}

test('mounting and binding a document do no network or timer work; CSS is injected once', async () => {
  const server = fakeServer();
  const { doc, container, timers, view } = mountView({ server });
  const second = mountTranslateView({ container: doc.createElement('div'), document: doc });
  view.setDocument({ kind: 'text', rel: 'a.txt', name: 'a.txt', text: english('Only') });
  await settle();
  assert.equal(server.calls.length, 0);
  assert.equal(timers.pendingCount, 0);
  assert.equal(container.children.length, 0);
  const links = doc.head.querySelectorAll('link');
  assert.deepEqual(links.map((l) => l.getAttribute('href')), ['/static/translate/translate.css']);
  assert.equal(view.canTranslate(), true);
  assert.equal(view.isOn(), false);
  second.dispose();
  view.dispose();
});

test('text document: immersive interleave, stage-0 batch, content-keyed cache, progress bar', async () => {
  const server = fakeServer({ translate: (body) => jsonResponse({ results: body.texts.map(() => ({ ok: true, text: ZH })) }) });
  const { doc, container, view, states, timers } = mountView({ server });
  view.setDocument({ kind: 'text', rel: 'docs/a.txt', name: 'a.txt', text: `${english('One')}\n\n${english('Two')}` });
  assert.equal(view.activate(), true);
  await settle();
  const root = container.children[0];
  assert.equal(root.classList.contains('tp-wrap'), true);
  const rows = byClass(root, 'tp-unit');
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[0].children.map((c) => c.className), ['tp-src', 'tp-zh']);
  assert.equal(rows[0].children[0].textContent, english('One'));
  assert.equal(rows[0].children[1].textContent, ZH);
  assert.deepEqual(server.translateBodies(), [{ texts: [english('One'), english('Two')], target: 'zh-Hans' }]);
  const gets = server.cacheBodies().filter((b) => b.get);
  assert.deepEqual(gets[0], { get: [cacheKey(english('One')), cacheKey(english('Two'))], src: 'docs/a.txt' });
  assert.ok(server.cacheBodies().some((b) => b.reconcile && b.reconcile.src === 'docs/a.txt' && b.reconcile.keys.length === 2));
  assert.equal(byClass(root, 'tp-bar-txt')[0].textContent, '2/2');
  assert.equal(states.at(-1).progressText, '译 2/2');
  const find = doc.getElementById('pvfind');
  assert.equal(find.hidden, false);
  find.click();
  const input = doc.getElementById('tpfindbar').querySelector('input');
  input.value = 'One';
  input.dispatch('input');
  timers.advance(120);
  assert.notEqual(doc.getElementById('tpfindn').textContent, '无');
  view.deactivate();
  assert.equal(find.hidden, true);
  assert.equal(doc.getElementById('tpfindbar'), null);
  assert.equal(noInnerHtml(container), true);
  view.dispose();
});

test('pages: four paint states, yellow block retry resends one block, whole-page stage-2 retry keeps stage 1', async () => {
  const doc = canvasDocument();
  const s1 = `# Introduction\n@@B\n${english('Alpha')}\n@@B\n${english('Beta')}`;
  let stage2Mode = 'echo-beta';
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) return jsonResponse({ results: [{ ok: true, text: s1 }] });
    if (stage2Mode === 'fail') return jsonResponse({ results: [{ ok: false, error: 'upstream_500' }] });
    return s2Reply(body, (b) => (stage2Mode === 'echo-beta' && b.startsWith('Beta') ? b : ZH));
  } });
  const { container, view } = mountView({ doc, server });
  const pdf = fakePdf([[textItem('Page one body.', 50, 700, { eol: true })]]);
  view.setDocument({ kind: 'pdf', rel: 'paper.pdf', name: 'paper.pdf', doc: pdf });
  view.activate();
  await settle(30);
  const root = container.children[0];
  assert.equal(byClass(root, 'tp-page-mark')[0].textContent, '第 1 页');
  const zh = byClass(root, 'tp-zh')[0];
  const blocks = byClass(zh, 'tp-blk');
  assert.equal(blocks.length, 3);
  assert.equal(blocks[2].classList.contains('tp-fallback'), true);
  assert.equal(byClass(blocks[1], 'tp-src')[0].textContent, english('Alpha'));
  const retry = byClass(blocks[2], 'tp-blk-retry')[0];
  assert.equal(retry.textContent, '重新翻译此段');
  assert.equal(byClass(zh, 'tp-page-retry2')[0].textContent, '重新翻译本页第二段');

  stage2Mode = 'ok';
  const before = server.translateBodies().length;
  retry.click();
  await settle(20);
  const resend = server.translateBodies().slice(before);
  assert.equal(resend.length, 1);
  assert.deepEqual(resend[0].blocks, [english('Beta')]);
  assert.equal(resend[0].ctx_before, english('Alpha').slice(-600));
  assert.equal(byClass(byClass(root, 'tp-zh')[0], 'tp-fallback').length, 0);

  // Whole-page stage-2 retry after a stage-2 failure: English blocks stay visible, only stage 2 re-runs.
  const pdf2 = fakePdf([[textItem('Another page body.', 50, 700, { eol: true })]], 'fp-2');
  stage2Mode = 'fail';
  view.setDocument({ kind: 'pdf', rel: 'other.pdf', name: 'other.pdf', doc: pdf2 });
  await settle(30);
  const zh2 = byClass(container.children[0], 'tp-zh')[0];
  const tip = byClass(zh2, 'tp-retry2')[0];
  assert.equal(tip.textContent, '译文未完成 · 重试翻译');
  assert.equal(byClass(zh2, 'tp-fallback').length, 3);
  stage2Mode = 'ok';
  const mark = server.calls.length;
  tip.click();
  await settle(30);
  const after = server.calls.slice(mark);
  assert.equal(after[0].path, '/api/tr/cache');
  assert.equal(JSON.parse(after[0].body.put[0].v).zh, '', 'bare envelope overwrites the stale translation first');
  assert.deepEqual(after.filter((c) => c.path === '/api/translate').map((c) => c.body.stage), [2]);
  assert.equal(after.some((c) => c.body.get), false, 'explicit retry skips the cache read-back');
  assert.equal(byClass(byClass(container.children[0], 'tp-zh')[0], 'tp-fallback').length, 0);
  assert.equal(noInnerHtml(container), true);
  view.dispose();
});

test('unreachable service and stage-1 failures render the legacy retry states', async () => {
  const doc = canvasDocument();
  let reply = () => jsonResponse({ error: 'upstream_unreachable' }, 503);
  const server = fakeServer({ translate: (body) => reply(body) });
  const { container, view } = mountView({ doc, server });
  view.setDocument({ kind: 'pdf', rel: 'p.pdf', name: 'p.pdf', doc: fakePdf([[textItem('Body.', 50, 700)]]) });
  view.activate();
  await settle(30);
  const zh = byClass(container.children[0], 'tp-zh')[0];
  assert.equal(zh.textContent, '翻译服务未启动');
  assert.equal(zh.listenerCount('click'), 0);
  reply = () => jsonResponse({ results: [{ ok: false, error: 'upstream_500' }] });
  view.setDocument({ kind: 'pdf', rel: 'q.pdf', name: 'q.pdf', doc: fakePdf([[textItem('Body.', 50, 700)]], 'fp-q') });
  await settle(30);
  const zh2 = byClass(container.children[0], 'tp-zh')[0];
  assert.equal(zh2.textContent, '读取页面失败 · 重试');
  assert.equal(zh2.classList.contains('tp-err'), true);
  zh2.click();
  zh2.click();
  assert.equal(zh2.listenerCount('click'), 0, 'retry handler detaches after one use');
  view.dispose();
});

test('deactivate stops scheduling, a document switch fences stale results, refresh purges both tiers', async () => {
  const gates = [];
  const server = fakeServer({ translate: async (body) => {
    await new Promise((resolve) => gates.push(resolve));
    return jsonResponse({ results: body.texts.map(() => ({ ok: true, text: ZH })) });
  } });
  const { container, view, timers, notices, storage } = mountView({ server });
  view.setDocument({ kind: 'text', rel: 'a.txt', name: 'a.txt', text: english('Old') });
  view.activate();
  await settle();
  assert.equal(gates.length, 1);
  view.setDocument({ kind: 'text', rel: 'b.txt', name: 'b.txt', text: english('New') });
  gates.shift()();
  await settle();
  const rows = byClass(container.children[0], 'tp-unit');
  assert.equal(rows.length, 1);
  assert.equal(rows[0].children[0].textContent, english('New'));
  assert.equal(rows[0].children[1].textContent, '…', 'the old document result never paints');
  view.deactivate();
  timers.advance(1000);
  const sent = server.translateBodies().length;
  gates.shift()?.();
  await settle();
  assert.equal(server.translateBodies().length, sent);
  view.activate();
  await settle();
  while (gates.length) { gates.shift()(); await settle(); }
  assert.equal(byClass(container.children[0], 'tp-unit')[0].children[1].textContent, ZH);
  const key = cacheKey(english('New'));
  assert.equal(storage.getItem(key) !== null, true);

  const pendingAsk = view.refresh();
  await settle(2);
  const ask = byClass(container.children[0], 'tp-ask')[0];
  assert.equal(ask.children[0].textContent, '清除此文件的译文并重新翻译？');
  ask.children[2].click();
  assert.equal(await pendingAsk, true);
  await settle();
  assert.deepEqual(server.cacheBodies().find((b) => b.purge), { purge: { src: 'b.txt', keys: [key] } });
  assert.equal(notices.at(-1), '已清空，正在重新翻译');
  view.dispose();
});

test('reading position: getState marks the unit under the anchor and applyMark places it back', async () => {
  const server = fakeServer({ translate: (body) => jsonResponse({ results: body.texts.map(() => ({ ok: true, text: ZH })) }) });
  const { container, view, timers } = mountView({ server });
  view.setDocument({ kind: 'text', rel: 'a.txt', name: 'a.txt', text: [english('One'), english('Two'), english('Three')].join('\n\n') });
  view.activate();
  await settle();
  assert.deepEqual(view.getState(), { on: true, mode: 'zh', mark: null });
  const flow = byClass(container.children[0], 'tp-flow')[0];
  view.units.forEach((u, i) => { u.el.offsetTop = i * 300; u.el.offsetHeight = 300; });
  flow.scrollTop = 400;
  const { mark } = view.getState();
  assert.equal(mark.sig, english('Two').slice(0, 40));
  assert.equal(mark.mode, 'zh');
  flow.scrollTop = 0;
  assert.equal(await view.applyMark(mark), true);
  assert.equal(Math.round(flow.scrollTop), 400);
  assert.equal(await view.applyMark({ sig: 'nothing like this exists anywhere', rel: 0, mode: 'zh' }), false);
  timers.advance(5000);
  view.dispose();
});

test('translation stream exposes #tpwrap/#tpflow and translate.css keeps full-width flow and crisp #tpfindbar', async () => {
  const { readFileSync } = await import('node:fs');
  const server = fakeServer({ translate: (body) => jsonResponse({ results: body.texts.map(() => ({ ok: true, text: ZH })) }) });
  const { doc, view } = mountView({ server });
  view.setDocument({ kind: 'text', rel: 'a.txt', name: 'a.txt', text: english('One') });
  view.activate();
  await settle();
  assert.equal(doc.getElementById('tpwrap')?.classList.contains('tp-wrap'), true);
  assert.equal(doc.getElementById('tpflow')?.classList.contains('tp-flow'), true);
  const css = readFileSync(new URL('../translate/translate.css', import.meta.url), 'utf8');
  assert.doesNotMatch(css, /max-width\s*:\s*56em/i, 'translation flow must not impose an artificial 56em max-width cap');
  assert.match(css, /\.tp-flow\s*\{[^}]*max-width:\s*none;/);
  assert.match(css, /#tpfindbar\s*\{[^}]*flex-wrap:\s*nowrap;[^}]*right:\s*10px;/);
  view.dispose();
});
