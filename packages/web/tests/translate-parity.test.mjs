import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import test from 'node:test';
import { createContext, runInContext } from 'node:vm';
import { createApiClient } from '../shared/api.js';
import { createMarkdownDom } from '../shared/md-dom.js';
import { closeInlineMath, mathStructureError, splitTableRow } from '../shared/md-rules.js';
import { cacheKey, createTranslationCacheClient, hashText, packEnv, unpackEnv } from '../translate/cache.js';
import { applyMarkToFlow, readFlowMark, syncPdfParagraphs } from '../translate/anchor.js';
import { createTranslationStream } from '../translate/stream-view.js';
import { checkableProse } from '../translate/prose.js';
import {
  applyCut, blockKind, canonS1, checkPageProse, composePage, foldCont, maskDisplayMath, pageSeam, pairUp, parseEnBlocks,
  parseZhBlocks, proseSendIds, referenceMask, replaceDupeHead, replyBlocks, seamAfter, sentenceEnds, splitRatio,
  stageOneError, stageTwoCacheError, stripSeams, trimOverlap, unmaskDisplayMath, wordSplit, zhStream,
} from '../translate/stages.js';
import {
  decideColumns, detectColumns, extractPage, pageTailFromTc, pageTextFromTc, rawItems, referenceLines,
} from '../translate/pdf-extract.js';
import { buildPdfUnits, extractMarkdown, extractText, probeSource, sourceKindFor, translatable } from '../translate/units.js';
import { exportPdfMd } from '../translate/export.js';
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
      if (body.replace) {
        const { k, v, expected } = body.replace;
        const matched = store.get(k) === expected;
        if (matched) { if (v === null) store.delete(k); else store.set(k, v); }
        return jsonResponse({ ok: true, replaced: matched });
      }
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
    body: async () => ({ image: 'QUJD', mime: 'image/jpeg', textlayer: `page ${page} text layer`, target: 'zh-Hans' }) };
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
  assert.equal(cacheKey('Hello world'), 'tp:6:zh-Hans:im-model:yekku5o2mw');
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
  // An echoed context section closes the block it interrupts; its text belongs to no block.
  assert.deepEqual([...parseZhBlocks('@@1\n甲\n@@CTX-AFTER\nLeaked next page text\n@@2\n乙')], [[1, '甲'], [2, '乙']]);
  // A reply with exactly n blocks whose only defect is a stray or repeated id is taken in order.
  assert.deepEqual([...replyBlocks('@@1\n甲\n@@3\n乙', 2)], [[1, '甲'], [2, '乙']]);
  assert.deepEqual([...replyBlocks('@@1\n甲\n@@1\n乙', 2)], [[1, '甲'], [2, '乙']]);
  assert.deepEqual([...replyBlocks('@@2\n乙', 2)], [[2, '乙']], 'a short reply keeps its ids');
  assert.deepEqual([...replyBlocks('@@1\n甲\n@@9\n多余', 1)], [[1, '甲']], 'an extra block is ignored, never shifted in');
  // Canonical stage 1: a page-number block is furniture; a heading block runs only to its line.
  assert.equal(canonS1('@@B\n## 1 Intro\n\nBody text of the section.\n@@B\n4'), '@@B\n## 1 Intro\n@@B\nBody text of the section.');
  const plain = `@@B\n## Title\n@@B\n${english('Alpha')}`;
  assert.equal(canonS1(plain), plain, 'untouched text is returned as is');
});

const TABLE_3 = 'Table 3: Results by method.\n| Method | Score |\n|---|---|\n| Baseline | $\\alpha = 0.1$ |';
const TABLE_6 = TABLE_3.replace('Table 3:', 'Table 6:');
const TABLE_ZH = '表：各方法的结果。\n| 方法 | 分数 |\n|---|---|\n| 基线 | $\\alpha = 0.1$ |';
const TABLE_TAIL = 'At $\\alpha = 0.1$,';
const TABLE_TAIL_ZH = '在 $\\alpha = 0.1$ 时，';
const FENCED_TABLE_3 = `@@B\n\`\`\`markdown\n${TABLE_3}\n@@B\n${TABLE_TAIL}\n\`\`\` `;
const FENCED_TABLE_6 = `\`\`\`markdown\n${TABLE_6}\n@@B\nSee Example 2018.\n\`\`\``;

test('PDF table fences are unwrapped before @@B splitting; old Chinese split fences fail cache admission', () => {
  const require = createRequire(import.meta.url);
  const doc = createFakeDocument();
  doc.compatMode = 'CSS1Compat';
  const ctx = createContext({ console, document: doc });
  runInContext(readFileSync(new URL('../vendor/dist/katex.min.js', import.meta.url), 'utf8'), ctx);
  const md = createMarkdownDom({ document: doc, markdownIt: require('../vendor/dist/markdown-it.min.js'), katex: ctx.katex });
  const render = (text) => {
    const host = doc.createElement('div');
    host.appendChild(md.toNodes(text, { doc: true }));
    return host;
  };
  const ovt = 'It is the only result we use.';
  const cases = [
    [FENCED_TABLE_3, '@@B\n', TABLE_3, TABLE_TAIL, TABLE_TAIL_ZH],
    [FENCED_TABLE_6, '', TABLE_6, 'See Example 2018.', '见 2018 年的例子。'],
  ];
  for (const [raw, prefix, table, tail, zhTail] of cases) {
    const [oldTable] = parseEnBlocks(raw);
    assert.equal(render(oldTable).querySelectorAll('pre code').length, 1, 'negative control: the raw split renders as code');
    const en = `${prefix}${table}\n@@B\n${tail}`;
    assert.equal(canonS1(raw), en);
    assert.equal(canonS1(en), en, 'canonical text is stable');
    assert.equal(stageOneError(en), '');
    const zh = `@@1\n${TABLE_ZH}\n@@2\n${zhTail}\n它是唯一使用的结果。`;
    const good = unpackEnv(packEnv({ en: raw, zh, ovt }));
    assert.deepEqual([good.valid, good.stage1, good.stage2, good.reason], [true, en, zh, null]);
    assert.equal(stageTwoCacheError(en, zh, { ovt }), '');
    for (const text of [parseEnBlocks(good.stage1)[0], parseZhBlocks(good.stage2).get(1)]) {
      const rendered = render(text);
      assert.equal(rendered.querySelectorAll('table').length, 1);
      assert.equal(rendered.querySelectorAll('table .katex').length, 1);
      assert.equal(rendered.querySelectorAll('pre').length, 0);
      assert.match(rendered.textContent, /^(?:Table [36]:|表：)/);
    }
    for (const [badZh, reason] of [
      [zh.replace('@@1\n', '@@1\n```markdown\n'), 'unexpected_code_fence'],
      [zh.replace('它是唯一', '```它是唯一'), 'unclosed_code_fence'],
      [zh + '\n```', 'unclosed_code_fence'],
    ]) {
      assert.equal(stageTwoCacheError(en, badZh, { ovt }), reason);
      const bad = unpackEnv(packEnv({ en: raw, zh: badZh, ovt }));
      assert.deepEqual([bad.valid, bad.stage1, bad.stage2, bad.reason], [true, en, '', reason]);
    }
  }
});

test('fence repairs are limited to Markdown wrappers and retain real listings', () => {
  const prose = 'The method returns a score.';
  const clean = `@@B\n${TABLE_3}\n@@B\n${prose}`;
  for (const fence of ['```', '~~~', '````md', '~~~gfm', '```MARKDOWN']) {
    const close = fence.match(/^[`~]+/)[0];
    assert.equal(canonS1(`${fence}\n${clean}\n${close}`), clean);
    assert.equal(canonS1(`@@B\n${fence}\n${TABLE_3}\n@@B\n${prose}\n${close}`), clean);
  }
  for (const fence of ['```markdown', '~~~md', '```gfm']) {
    const close = fence.slice(0, 3);
    for (const ending of ['', `\n${close}`]) {
      assert.equal(canonS1(`@@B\n${prose}\n@@B\n${fence}\n${TABLE_3}${ending}`), `@@B\n${prose}\n@@B\n${TABLE_3}`);
    }
  }
  const code = ['```algorithm\n1: for each $x$ in $D$\n```', '```\nprint("$HOME")\n```',
    '~~~python\nprint("$HOME")\n~~~', '````python\ns = """\n```markdown\ninside code\n```\n"""\n````'];
  const mixed = `@@B\n${TABLE_3}\n@@B\n${code[0]}\n@@B\n${code[1]}`;
  assert.equal(canonS1(`\`\`\`\`markdown\n${mixed}\n\`\`\`\``), mixed, 'only the outer wrapper is removed');
  for (const listing of code) {
    const short = `@@B\n${listing}`;
    const long = `${short}\n@@B\n${prose}\n@@B\n${listing}`;
    for (const en of [short, long]) {
      assert.equal(canonS1(en), en);
      assert.equal(stageOneError(en), '');
      const zh = en === short ? `@@1\n${listing}` : `@@1\n${listing}\n@@2\n${ZH}\n@@3\n${listing}`;
      assert.equal(unpackEnv(packEnv({ en, zh })).stage2, zh);
    }
  }
  const en = `@@B\n${prose}`;
  assert.equal(stageOneError(canonS1('@@B\n```algorithm\n1: reverse order')), 'unclosed_code_fence');
  assert.equal(stageOneError(`@@B\n${prose}\n~~~md\n${TABLE_3}\n~~~`), 'unexpected_code_fence');
  assert.equal(stageTwoCacheError(en, `@@1\n${code[0]}`), 'unexpected_code_fence');
  assert.equal(stageTwoCacheError(en, `@@1\n\`\`\`md\n${TABLE_ZH}\n\`\`\``), 'unexpected_code_fence');
});

test('Stage-2 protocol wrappers are unwrapped without treating actual code slots as wrappers', () => {
  const zh = `@@1\n${TABLE_ZH}\n@@2\n${ZH}`;
  for (const [open, close] of [['```markdown', '```'], ['~~~md', '~~~'], ['````gfm', '````'], ['```', '```']]) {
    const wrapped = `${open}\n${zh}\n${close} `;
    assert.equal(zhStream(parseZhBlocks(wrapped)), zh);
    assert.equal(zhStream(replyBlocks(wrapped, 2)), zh);
  }
  const en = `@@B\n${TABLE_3}\n@@B\n${english('Last')}`;
  assert.equal(unpackEnv(packEnv({ en, zh: `\`\`\`markdown\n${zh}\n\`\`\`` })).stage2, zh,
    'a complete outer wrapper is stripped from the cached stream');
  const listing = '```\nprint("$HOME")\n```';
  assert.equal(replyBlocks(`@@1\n${listing}`, 1).get(1), listing);
});

test('foldCont joins math-interrupted sentences; pairUp restores the order', () => {
  const unfinished = 'The two conditional expectations defined in the previous section are combined as';
  const blocks = ['## Method', unfinished, '$$a+b=c$$', 'where c is the total.', '| a | b |\n|---|---|'];
  const { send, plan } = foldCont(blocks);
  assert.deepEqual(send, ['## Method', `${unfinished}\n\n$$a+b=c$$\n\nwhere c is the total.`, blocks[4]]);
  assert.deepEqual(plan.map((p) => p.kind), ['plain', 'join', 'plain']);
  assert.deepEqual(plan[1].eq, [2]);
  const zhMap = new Map([[1, '## 方法'], [2, '两个条件期望合并为\n\n$$a + b = c$$\n\n其中 c 为总数。'], [3, '| 甲 |']]);
  const paired = pairUp(blocks, plan, zhMap);
  assert.equal(paired.zh[1], '两个条件期望合并为\n\n$$a+b=c$$\n\n其中 c 为总数。', 'formula restored from the English source');
  assert.deepEqual([paired.zh[2], paired.zh[3]], ['', '']);
  // Formula count mismatch is rejected (null) so the queue retries or falls back instead of guessing placement.
  const mismatch = pairUp(blocks, plan, new Map([[2, '两个条件期望合并为一个整体，其中 c 为总数，这句话足够长。']]));
  assert.equal(mismatch.zh[1], null);
  const table = foldCont(['A long unfinished sentence that is interrupted by a table and keeps', '| x |', 'going here.']);
  assert.deepEqual(table.plan[0].mid, [1]);
  assert.equal(table.send[0], 'A long unfinished sentence that is interrupted by a table and keeps going here.');
});

test('foldCont: a cut sentence goes on after every equation in between, and never with another equation', () => {
  const open = 'The height of the tower over the harbour at noon is given by the two relations\n[[EQ-CONT]]';
  const blocks = [open, '$$h=2a$$', '$$a=3b$$', 'where b is the length of the shadow.', 'Next paragraph.'];
  const { send, plan } = foldCont(blocks);
  assert.deepEqual(plan.map((p) => p.kind), ['join', 'plain']);
  assert.deepEqual([plan[0].parts, plan[0].eq], [[0, 3], [1, 2]]);
  const reply = '塔高由下面两式给出\n\n$$h=2a$$\n\n$$a=3b$$\n\n其中 b 是影长。';
  const { zh } = pairUp(blocks, plan, new Map([[1, reply], [2, '下一段。']]));
  assert.deepEqual(zh, [reply, '', '', '', '下一段。']);
  assert.equal(send.length, 2);
  // Nothing goes on: each block stands alone, so the sentence can still be translated.
  for (const rest of [[], ['## Next section'], ['```\ncode\n```']]) {
    const alone = foldCont([open, '$$h=2a$$', '$$a=3b$$', ...rest]);
    assert.equal(alone.plan.every((p) => p.kind === 'plain'), true);
  }
});

test('stage 1: a statement written as one formula per printed line becomes a paragraph again', () => {
  const lead = 'Let $b$ be the length of the shadow.\n[[EQ-CONT]]';
  const lines = [
    '$$\\text{Theorem 4 (Height of the tower).} \\text{ Let } b \\ge 1 \\text{ and } h = \\max_i b_i. \\text{ Under Condi-}\n$$',
    '$$\\text{tions 2–3, every tower with a flat roof } (r_i = \\{1, \\dots, N\\}) \\text{ and a wall of height}\n$$',
    '$$\\quad \\eta = \\sqrt{b / (hN)} \\text{ or more satisfies}$$',
  ];
  const en = canonS1(`@@B\n${[lead, ...lines, '$$h \\le 2b. \\tag{7}$$', 'Done.'].join('\n@@B\n')}`);
  assert.deepEqual(parseEnBlocks(en), [
    'Let $b$ be the length of the shadow.',
    'Theorem 4 (Height of the tower). Let $b \\ge 1$ and $h = \\max_i b_i$. Under Conditions 2–3, every tower with a flat roof '
      + '$(r_i = \\{1, \\dots, N\\})$ and a wall of height $\\eta = \\sqrt{b / (hN)}$ or more satisfies',
    '$$h \\le 2b. \\tag{7}$$',
    'Done.',
  ]);
  assert.equal(canonS1(en), en, 'stable');
  const styled = canonS1('@@B\n$$\\textbf{Theorem 4.} \\textit{ Every tower in the old harbour has height } h_i$$');
  assert.equal(parseEnBlocks(styled)[0], '**Theorem 4.** *Every tower in the old harbour has height* $h_i$');
});

test('a table stored without its divider line is repaired in both languages', () => {
  const body = (a, b) => `Table 1: boxes in the store room.\n| | ${a} |\n| \\midrule |\n| ${b} | 2 |\n| x | 3 |`;
  const env = unpackEnv({ v: 6, s2v: 8, en: `@@B\n${body('Count', 'Blue boxes')}`, zh: `@@1\n${body('数量', '蓝色箱子')}` });
  assert.equal(env.reason, null);
  assert.match(env.stage1, /\| \| Count \|\n\| --- \| --- \|\n\| \\midrule \|/);
  assert.match(env.stage2, /\| \| 数量 \|\n\| --- \| --- \|\n\| \\midrule \|/);
});

test('stage 1: real equations keep their words inside the formula', () => {
  for (const eq of [
    '$$\\text{Attention}(Q, K, V) = \\text{softmax}(QK^\\top) V$$',
    '$$\\text{minimize } f(x) \\quad \\text{subject to } g(x) \\le 0$$',
    '$$f(x) = \\begin{cases} 1 & \\text{if the tower stands on the western side of the harbour} \\\\ 0 & \\text{otherwise} \\end{cases}$$',
    '$$h = \\text{the height of the tower at noon on a clear day} \\tag{3}$$',
    '$$r = \\frac{\\text{number of towers that are taller than the wall}}{\\text{number of towers}}$$',
    '$$\\left( \\text{all towers that stand in the old harbour} \\right)^2$$',
  ]) {
    const en = `@@B\n${eq}\n@@B\n${eq}`;
    assert.deepEqual(parseEnBlocks(canonS1(en)), parseEnBlocks(en), eq);
  }
});

test('sentence rule: masked math, decimals, abbreviations, emphasis closers and single initials', () => {
  const at = (s) => sentenceEnds(s).map((e) => s.slice(0, e.end));
  assert.deepEqual(at('A value of 0.0308 holds. Next one.'), ['A value of 0.0308 holds.', 'A value of 0.0308 holds. Next one.']);
  assert.deepEqual(at('See Fig. 3 and Eq. 2, e.g. here, i.e. there, et al. too. End'), ['See Fig. 3 and Eq. 2, e.g. here, i.e. there, et al. too.']);
  assert.deepEqual(at('The bound $a. b$ stays. done'), ['The bound $a. b$ stays.'], 'a dot inside math never ends a sentence');
  const bold = '**Modeling boundary.** Modeling text follows';
  const [b0] = sentenceEnds(bold);
  assert.deepEqual([bold.slice(0, b0.end), bold.slice(b0.next)], ['**Modeling boundary.**', 'Modeling text follows']);
  assert.deepEqual(at('Tables appear in Appendices A and B.'), ['Tables appear in Appendices A and B.']);
});

test('seams are read off both pages\' labelled stage-1 blocks', () => {
  const open = 'Because the bead floats in a chamber with almost no friction, any swing still left when';
  assert.equal(seamAfter(open), true);
  assert.equal(seamAfter(`${open} the run ends.`), false);
  assert.equal(seamAfter(`${open} shown in Fig.`), true, 'a dot after an abbreviation does not finish the block');
  assert.equal(seamAfter('Secondary sweeps and complete numerical tables appear in Appendices A and B.'), false);
  assert.equal(seamAfter('**Stochastic heating and backaction limits across the readout sweep.**'), false);
  assert.equal(seamAfter('# Heading without punctuation that is quite long indeed for sure'), false);
  assert.deepEqual(['[[FIGURE]] Figure 1: bench.', 'Table 2: results\n| a | b |\n|---|---|', '$$x$$', '```\nx = 1\n```', '## Method', 'Prose.']
    .map(blockKind), ['figure', 'table', 'equation', 'code', 'heading', 'body']);
  const prev = [english('Lead'), open];
  const cont = 'the well stops keeps ringing as an undamped swing.';
  const head = `${cont} In a processor this spoils the next step.`;
  const seam = (next, p = prev, pk = new Set(), nk = new Set()) => pageSeam(p, pk, next, nk);
  assert.deepEqual(seam(['[[FIGURE]] Figure 1: bench.', head, english('Next')]), { tail: 1, head: 1, at: cont.length, cont },
    'a figure-first page continues after its figure');
  assert.equal(seam(['Table 2: results\n| a | b |\n|---|---|', head]).head, 1, 'a table-first page continues after the table and its caption');
  assert.equal(seam(['# 2 System Model', head]), null, 'a heading opens no continuation');
  assert.equal(seam([head], [english('Lead'), english('Done')]), null, 'a finished last sentence opens no seam');
  assert.equal(seam([head], [open, '[[FIGURE]] Figure 9: trailing plot.']).tail, 0, 'trailing assets are skipped');
  assert.equal(seam([head], prev, new Set([1])), null, 'reference blocks never join');
  const whole = 'the run keeps going without any end in this block';
  assert.deepEqual(seam([whole]), { tail: 1, head: 0, at: whole.length, cont: whole });
  assert.deepEqual(applyCut(['[[FIGURE]] F', head], [1, cont.length]), ['[[FIGURE]] F', cont, 'In a processor this spoils the next step.']);
  assert.deepEqual(applyCut([whole], [0, whole.length]), [whole], 'nothing to split off');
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
  const curMerged = [{ en: 'expectations are equal.', md: '期望是相等的。' }, { en: 'Next.', md: '下一句话。' }];
  assert.equal(replaceDupeHead(cur, curMerged, prev), true);
  assert.deepEqual(curMerged.map((b) => b.md), [prev.ovSplit, '下一句话。'], 'the continued-sentence block is replaced whole');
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

test('stripSeams removes seam markers from both languages and drops a first block left empty', () => {
  const merged = [{ en: '[[FIGURE]] Figure 1', md: '[[图]] 图 1' }, { en: '[[PAGE-CONT]] tail words', md: '[续前页] 尾部' }];
  stripSeams(merged);
  assert.deepEqual(merged.map((b) => [b.en, b.md]), [['[[FIGURE]] Figure 1', '[[图]] 图 1'], ['tail words', '尾部']]);
  const lead = [{ en: '[[EQ-CONT]]', md: '[[EQ-CONT]]' }, { en: 'b', md: '乙' }];
  stripSeams(lead);
  assert.deepEqual(lead.map((b) => b.md), ['乙']);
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
  assert.deepEqual(await pages[2].body(), { image: 'IMG3', mime: 'image/jpeg', textlayer: 'Third page body.', target: 'zh-Hans' },
    'stage 1 reads one page: no neighbour text is sent');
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
  h.units[1].cut = [0, cont.length];
  h.paint(h.units[1], [cont, next]);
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
  assert.deepEqual(bodies[0], { image: 'QUJD', mime: 'image/jpeg', textlayer: 'page 1 text layer', target: 'zh-Hans', stage: 1 });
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

test('stage-2 output is taken by id only (CTX sections and extra blocks dropped); a server prose_echo fails stage 2', async () => {
  const s1 = english('Alpha');
  const leaky = `@@CTX-BEFORE\nLeaked context before\n\n@@1\n${ZH}\n@@2\nExtra leaked block\n@@CTX-AFTER\nLeaked after`;
  const server = fakeServer({ translate: (body) => jsonResponse({ results: [{ ok: true, text: body.stage === 1 ? `${s1}\n@@B\n` : leaky }] }) });
  const u = pageUnit(1);
  const h = queueHarness(server, { pages: [u] });
  h.queue.add([u]);
  await settle();
  assert.equal(h.done[0].res.zh, `@@1\n${ZH}`, 'only the requested ids are kept, in the canonical stream');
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

test('a replacement queue starts stage 1 independently and an obsolete response cannot backfill', async () => {
  const u = pageUnit(1);
  let release;
  const text = (seed) => `@@B\n${english(seed)}`;
  const writes = [];
  const done = [];
  const sent = [];
  const api = { postJson: async (_path, body) => {
    const first = sent.push(body.stage) === 1;
    if (first) await new Promise((resolve) => { release = resolve; });
    const value = body.stage === 2 ? `@@1\n${ZH}` : text(first ? 'Old' : 'New');
    return { ok: true, data: { results: [{ ok: true, text: value }] } };
  } };
  const cache = { getLocal: () => undefined, putPage: (_key, value) => writes.push(JSON.parse(value)) };
  const create = () => createTranslationQueue({ api, cache, mode: 'page', pages: () => [u], onDone: (_u, res) => done.push(res) });
  const first = create();
  first.add([u], true);
  await settle();
  assert.deepEqual(sent, [1]);
  first.cancel();

  u.enqueued = false;
  const replacement = create();
  replacement.add([u], true);
  await settle();
  assert.deepEqual(sent, [1, 1, 2]);
  release();
  await settle();
  assert.equal(u.en, text('New'));
  assert.deepEqual(writes.map(({ en, zh }) => [en, zh]), [[text('New'), ''], [text('New'), `@@1\n${ZH}`]]);
  assert.deepEqual(done, [{ ok: true, en: text('New'), zh: `@@1\n${ZH}` }]);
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

test('server cache heals a split PDF wrapper by sending clean Stage 1 and overfill to Stage 2 only', async () => {
  const tail = `${TABLE_TAIL} we average the results from all previous experiments because`;
  const ovt = 'it is the only result we use.';
  const zhTail = `${TABLE_TAIL_ZH}我们对之前的所有实验结果求平均，因为`;
  const oldZh = `@@1\n\`\`\`markdown\n${TABLE_ZH}\n@@2\n${zhTail}\n\`\`\`它是唯一使用的结果。`;
  const raw = packEnv({ en: FENCED_TABLE_3.replace(TABLE_TAIL, tail), zh: oldZh, ov: ovt.length + 1, ovt });
  const freshZh = `@@1\n${TABLE_ZH}\n@@2\n${zhTail}它是唯一使用的结果。`;
  // Fresh response has a page-wide wrapper and individual leaked delimiter lines in both slots.
  const split = freshZh.replace('@@1\n', '@@1\n```markdown\n') + '\n```';
  const reply = `\`\`\`\`markdown\n${split}\n\`\`\`\``;
  const server = fakeServer({ translate: () => jsonResponse({ results: [{ ok: true, text: reply }] }) });
  const u = pageUnit(1);
  const next = pageUnit(2, `@@B\n${ovt} ${english('Next')}`);
  const key = unitCacheKey(u);
  server.store.set(key, raw);
  const h = queueHarness(server, { pages: [u, next] });
  h.queue.add([u]);
  await settle();
  assert.deepEqual(server.translateBodies().map((b) => [b.stage, b.blocks]), [[2, [TABLE_3, `${tail} ${ovt}`]]]);
  const cleanEn = `@@B\n${TABLE_3}\n@@B\n${tail}`;
  assert.deepEqual(server.cacheBodies().find((b) => b.replace)?.replace,
    { k: key, v: packEnv({ en: cleanEn }), expected: raw, src: 'paper.pdf' });
  assert.deepEqual(h.done[0].res, { ok: true, en: cleanEn, zh: freshZh });
  const cached = unpackEnv(server.store.get(key));
  assert.deepEqual([cached.stage2, cached.ovt], [freshZh, ovt]);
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
  assert.equal(byClass(zh, 'tp-page-retry2')[0].textContent, '重新翻译本页');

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

  // A block that stage 2 keeps refusing may come from a bad transcription: the second try reads the page again.
  stage2Mode = 'echo-beta';
  view.setDocument({ kind: 'pdf', rel: 'third.pdf', name: 'third.pdf', doc: fakePdf([[textItem('Third page body.', 50, 700, { eol: true })]], 'fp-3') });
  await settle(30);
  const stages = async () => {
    const from = server.translateBodies().length;
    byClass(byClass(container.children[0], 'tp-zh')[0], 'tp-page-retry2')[0].click();
    await settle(30);
    return server.translateBodies().slice(from).map((b) => b.stage);
  };
  assert.equal((await stages()).includes(1), false);
  assert.equal((await stages())[0], 1);
  assert.equal((await stages()).includes(1), false, 'and the one after that starts over');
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

// ── sentences cut by a figure or by a page break ──────────────────────────────────────────────
const CUT_OPEN = 'The bench controller keeps the leftover swing of the bead small while the transport segment';
const CUT_FIG = '[[FIGURE]] Figure 1: Synthetic bench layout showing the segmented rail, both transport zones, the drive electrodes and the readout probe.';
const CUT_REST = 'finishes inside the prescribed window of time.';
const ZH_FIG = '[[FIGURE]] 图 1：合成的实验台布局，标出分段导轨、两个输运区、驱动电极和读出探针。';
const ZH_CUT = '控制器在输运段于规定时间窗内完成时，使小珠残余的摆动保持很小。';
const P1_BODY = 'Section one sets up the synthetic bench used throughout this report and fixes the notation. The bench moves a '
  + 'charged bead between two zones of a segmented rail. Moving the bead within one swing period keeps the schedule short, '
  + 'but a finite push makes the bead trail the moving well and pick up energy. Because the bead floats in a chamber with '
  + 'almost no friction, any swing that is still left when';
test('a captioned figure inside a joined sentence gets its own slot: paired back, echo-checked, never filled with English', () => {
  const blocks = [CUT_OPEN, CUT_FIG, CUT_REST];
  const { send, plan } = foldCont(blocks);
  assert.deepEqual(send, [CUT_FIG, `${CUT_OPEN} ${CUT_REST}`], 'the caption goes first so the last slot keeps the prose');
  assert.deepEqual(plan, [{ kind: 'plain', i: 1, inside: 0, sendIdx: 0 }, { kind: 'join', parts: [0, 2], mid: [], sendIdx: 1 }]);
  const wordless = foldCont([CUT_OPEN, '[[FIGURE]]', CUT_REST]);
  assert.deepEqual([wordless.plan[0].mid, wordless.send.length], [[1], 1], 'a figure without words is still copied verbatim');
  const zhMap = new Map([[1, ZH_FIG], [2, ZH_CUT]]);
  assert.deepEqual(pairUp(blocks, plan, zhMap).zh, [ZH_CUT, ZH_FIG, '']);
  const u = { kind: 'page', page: 1, text: '' };
  const en = blocks.join('\n@@B\n');
  const painted = composePage([u], u, { en, zh: zhStream(zhMap) });
  assert.deepEqual(painted.merged.map((b) => [b.md, Boolean(b.fallback)]), [[ZH_CUT, false], [ZH_FIG, false]]);
  assert.equal(painted.merged[1].en, CUT_FIG, 'the English caption stays the source line under the translation');
  // No translation for the caption: a yellow fallback block, never English presented as the translation.
  assert.equal(pairUp(blocks, plan, new Map([[2, ZH_CUT]])).zh[1], null);
  const missing = composePage([u], u, { en, zh: `@@2\n${ZH_CUT}` });
  assert.deepEqual(missing.merged.map((b) => Boolean(b.fallback)), [false, true]);
  // An echoed caption is caught by the per-block check and maps back to its own send slot.
  const check = checkPageProse([u], u, blocks, new Map([[1, CUT_FIG], [2, ZH_CUT]]), []);
  assert.deepEqual(check.echoed, [2]);
  assert.deepEqual(proseSendIds(check, check.echoed), [1]);
});

const P2_FIRST = 'the well stops keeps ringing as an undamped swing.';
const P2_REST = 'In a processor this leftover motion spoils the next operation and forces a slow cooling step [3].';

test('cross-page sentence: the continued sentence is a block of its own, replaced whole by the previous page\'s back half', () => {
  const ovText = P2_FIRST;
  const p1 = { kind: 'page', page: 1, text: '', ovLen: ovText.length + 1, ovText };
  const p2 = { kind: 'page', page: 2, text: '', cut: [1, P2_FIRST.length] };
  const en1 = [english('Opening'), P1_BODY].join('\n@@B\n');
  const zh1 = `@@1\n${ZH}\n@@2\n因为小珠悬浮在几乎没有摩擦的腔体中，导轨停止时残留的任何摆动都会作为无阻尼振荡持续存在。`;
  const en2 = [CUT_FIG, `${P2_FIRST} ${P2_REST}`].join('\n@@B\n');
  const zh2 = `@@1\n${ZH_FIG}\n@@2\n本页自己译出的同一句。\n@@3\n在处理器中，这种残余运动会破坏下一步操作。`;
  const pages = [p1, p2];
  composePage(pages, p1, { en: en1, zh: zh1 });
  assert.ok(p1.ovSplit, 'fixture: page 1 hands a back half to page 2');
  const painted = composePage(pages, p2, { en: en2, zh: zh2 });
  assert.deepEqual([p2.cont, p2.contIdx], [true, 1], 'the continued block is known from the stored cut');
  assert.deepEqual(painted.merged.map((b) => b.md), [ZH_FIG, p1.ovSplit, '在处理器中，这种残余运动会破坏下一步操作。']);
  // The export assembles the same seam.
  const x1 = { ...p1, en: en1, zh: zh1, ovSplit: '' };
  const x2 = { ...p2, en: en2, zh: zh2 };
  const exported = exportPdfMd([x1, x2]).md;
  assert.ok(x1.ovSplit && exported.includes(x1.ovSplit));
  assert.doesNotMatch(exported, /本页自己译出的同一句/);
  assert.match(exported, /合成的实验台布局/);
  // Before page 1 is translated page 2 keeps its own translation of the sentence.
  const alone = composePage([{ kind: 'page', page: 1, text: '' }, { ...p2 }], { ...p2 }, { en: en2, zh: zh2 });
  assert.match(alone.merged[1].md, /本页自己译出的同一句/);

  // The page ends inside a sentence cut by a figure: the overfill is trimmed from the sentence, not the caption.
  const p3 = { kind: 'page', page: 3, text: '', ovLen: ovText.length + 1, ovText };
  const en3 = [english('Lead'), CUT_OPEN, CUT_FIG, 'and hands the bead over to the next rail segment where the swing'].join('\n@@B\n');
  const zh3 = `@@1\n${ZH}\n@@2\n${ZH_FIG}\n@@3\n我们现在证明这两个条件期望是相等的。随后下一页还有更多内容在这里出现。`;
  const tail = composePage([p3], p3, { en: en3, zh: zh3 });
  assert.equal(tail.merged[2].md, ZH_FIG);
  assert.ok(p3.ovSplit && tail.merged[1].md !== '我们现在证明这两个条件期望是相等的。随后下一页还有更多内容在这里出现。');
});

function twoPageServer(page2) {
  return fakeServer({ translate: (body) => {
    if (body.stage === 1) {
      const text = body.textlayer.startsWith('page 1') ? `@@B\n${english('Intro')}\n@@B\n${P1_BODY}` : page2;
      return jsonResponse({ results: [{ ok: true, text }] });
    }
    return s2Reply(body);
  } });
}

test('wiring: a seam is decided from both stage-1 outputs; the overfill and the split are exact and cached', async () => {
  const server = twoPageServer(`@@B\n${CUT_FIG}\n@@B\n${P2_FIRST} ${P2_REST}\n@@B\n${english('Next')}`);
  const p1 = pageUnit(1);
  const p2 = pageUnit(2);
  const h = queueHarness(server, { pages: [p1, p2] });
  h.queue.add([p1, p2]);
  await settle(80);
  const s2 = server.translateBodies().filter((b) => b.stage === 2);
  const of = (lead) => s2.find((b) => b.blocks[0].startsWith(lead));
  assert.deepEqual(of('Intro').blocks, [english('Intro'), `${P1_BODY} ${P2_FIRST}`], 'page 1 carries exactly the continued sentence');
  assert.deepEqual(of('[[FIGURE]]').blocks, [CUT_FIG, P2_FIRST, P2_REST, english('Next')], 'page 2 sends that sentence as its own block');
  assert.deepEqual([p1.ovText, p1.ovLen, p2.cut], [P2_FIRST, P2_FIRST.length + 1, [1, P2_FIRST.length]]);
  const env = (u) => JSON.parse(server.store.get(unitCacheKey(u)));
  assert.deepEqual([env(p1).ovt, env(p2).cut], [P2_FIRST, [1, P2_FIRST.length]]);
  for (const b of server.translateBodies().filter((x) => x.stage === 1)) assert.equal('prev_tail' in b, false);
});

test('manual repair reuses both seams, adjacent context, page IDs and cached cut', async (t) => {
  const middleTail = 'The next run repeats the procedure on a second fixture under the same load and temperature used by the previous test and ends just as';
  const lastHead = 'the instrument completes its final readout.';
  const stageOne = [
    `@@B\n${english('Opening')}\n@@B\n${P1_BODY}`,
    `@@B\n${CUT_FIG}\n@@B\n${P2_FIRST} ${P2_REST}\n@@B\n${middleTail}`,
    `@@B\n${lastHead} ${english('Closing')}`,
  ];
  const overfill = `${middleTail} ${lastHead}`;
  let repair = false;
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) {
      const page = Number(body.textlayer.match(/Page (\d)/)?.[1]);
      return jsonResponse({ results: [{ ok: true, text: stageOne[page - 1] }] });
    }
    const text = body.blocks.flatMap((block, i) => {
      if (block === overfill && !repair) return [];
      const id = repair ? 9 : i + 1;
      return [`@@${id}\n${block === CUT_FIG ? ZH_FIG : ZH}`];
    }).join('\n');
    return jsonResponse({ results: [{ ok: true, text }] });
  } });
  const { container, view, storage } = mountView({ doc: canvasDocument(), server });
  t.after(() => view.dispose());
  const doc = fakePdf([1, 2, 3].map((page) => [textItem(`Page ${page} body.`, 50, 700, { eol: true })]), 'fp-three');
  view.setDocument({ kind: 'pdf', rel: 'three.pdf', doc });
  view.activate();
  await settle(40);
  const middle = view.units.find((u) => u.kind === 'page' && u.page === 2);
  const key = unitCacheKey(middle);
  const original = JSON.parse(server.store.get(key));
  assert.deepEqual(original.cut, [1, P2_FIRST.length]);
  assert.equal(original.ovt, lastHead);
  assert.equal(parseZhBlocks(original.zh).has(4), false);
  const batchRequests = server.translateBodies().filter((b) => b.stage === 2 && b.blocks.includes(overfill));
  assert.deepEqual(batchRequests.map((b) => b.blocks), [[CUT_FIG, P2_FIRST, P2_REST, overfill], [overfill]]);
  assert.deepEqual(batchRequests.map((b) => b.ctx_before), [P1_BODY, P1_BODY]);
  // The next page's stage 2 may split its first block concurrently; each batch snapshot is consistent.
  assert.ok([lastHead, `${lastHead} ${english('Closing')}`].includes(batchRequests[0].ctx_after));
  assert.equal(batchRequests[1].ctx_after, batchRequests[0].ctx_after);
  assert.deepEqual(view.progress(), { done: 3, total: 3 });

  repair = true;
  const mark = server.translateBodies().length;
  const [button] = byClass(container, 'tp-blk-retry');
  assert.ok(middle.el.contains(button));
  button.click();
  await settle();
  assert.deepEqual(server.translateBodies().slice(mark), [{ stage: 2, target: 'zh-Hans',
    ctx_before: P2_REST, ctx_after: lastHead, blocks: [overfill] }]);
  assert.equal(byClass(middle.el, 'tp-fallback').length, 0);
  const repaired = JSON.parse(server.store.get(key));
  assert.deepEqual(repaired, { ...original, zh: `${original.zh}\n@@4\n${ZH}` });
  assert.deepEqual(JSON.parse(JSON.parse(storage.getItem(key)).z), repaired);
});

test('wiring: a heading-first next page opens no seam (negative control)', async () => {
  const server = twoPageServer(`@@B\n# 2 System Model\n@@B\n${P2_FIRST} ${P2_REST}`);
  const p1 = pageUnit(1);
  const p2 = pageUnit(2);
  const h = queueHarness(server, { pages: [p1, p2] });
  h.queue.add([p1, p2]);
  await settle(40);
  const s2 = server.translateBodies().filter((b) => b.stage === 2);
  assert.deepEqual(s2.find((b) => b.blocks[0].startsWith('Intro')).blocks, [english('Intro'), P1_BODY]);
  assert.deepEqual([p1.ovLen, p2.cut], [0, null]);
});

test('page job: a block missing from the stage-2 reply is re-sent alone', async () => {
  const s1 = `${english('Alpha')}\n@@B\n${english('Beta')}`;
  let drop = true;
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) return jsonResponse({ results: [{ ok: true, text: s1 }] });
    const text = body.blocks.map((b, i) => (drop && b.startsWith('Beta') ? '' : `@@${i + 1}\n${ZH}`)).filter(Boolean).join('\n');
    drop = false;
    return jsonResponse({ results: [{ ok: true, text }] });
  } });
  const u = pageUnit(1);
  const { queue, done } = queueHarness(server, { pages: [u] });
  queue.add([u]);
  await settle();
  const s2 = server.translateBodies().filter((b) => b.stage === 2);
  assert.deepEqual(s2.map((b) => b.blocks), [[english('Alpha'), english('Beta')], [english('Beta')]]);
  assert.equal(done[0].res.zh, `@@1\n${ZH}\n@@2\n${ZH}`);
});

test('pages: a missing caption from inside a joined sentence is a yellow block whose retry resends exactly that caption', async () => {
  const doc = canvasDocument();
  const s1 = `@@B\n${CUT_OPEN}\n@@B\n${CUT_FIG}\n@@B\n${CUT_REST}`;
  let dropCaption = true;
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) return jsonResponse({ results: [{ ok: true, text: s1 }] });
    const text = body.blocks.map((b, i) => (b !== CUT_FIG ? `@@${i + 1}\n${ZH_CUT}` : dropCaption ? '' : `@@${i + 1}\n${ZH_FIG}`))
      .filter(Boolean).join('\n');
    return jsonResponse({ results: [{ ok: true, text }] });
  } });
  const { container, view } = mountView({ doc, server });
  view.setDocument({ kind: 'pdf', rel: 'cut.pdf', name: 'cut.pdf', doc: fakePdf([[textItem('Page body.', 50, 700, { eol: true })]], 'fp-cut') });
  view.activate();
  await settle(30);
  assert.deepEqual(server.translateBodies().filter((b) => b.stage === 2).map((b) => b.blocks),
    [[CUT_FIG, `${CUT_OPEN} ${CUT_REST}`], [CUT_FIG]], 'the missing caption is re-sent alone once');
  const zh = byClass(container.children[0], 'tp-zh')[0];
  const blocks = byClass(zh, 'tp-blk');
  assert.deepEqual(blocks.map((b) => b.classList.contains('tp-fallback')), [false, true],
    'the English caption is never shown as its translation');
  dropCaption = false;
  const before = server.translateBodies().length;
  byClass(blocks[1], 'tp-blk-retry')[0].click();
  await settle(20);
  assert.deepEqual(server.translateBodies().slice(before).map((b) => b.blocks), [[CUT_FIG]]);
  const after = byClass(byClass(container.children[0], 'tp-zh')[0], 'tp-blk');
  assert.deepEqual(after.map((b) => b.classList.contains('tp-fallback')), [false, false]);
  assert.match(after[1].textContent, /合成的实验台布局/);
  view.dispose();
});

test('stage-1 math gate: retries once on unclosed math or truncation, refuses to cache persistent failure, normalizes external numbers', async () => {
  const broken = '@@B\n$$a + b = c\n@@B\nNext paragraph.';
  const fixed = `@@B\n${english('Lead')} and becomes\n@@B\n$$a + b = c$$ (7)\n@@B\nwhere $c$ is fixed.`;
  let s1Calls = 0;
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) {
      s1Calls++;
      return jsonResponse({ results: [{ ok: true, text: s1Calls === 1 ? broken : fixed }] });
    }
    return s2Reply(body, (b) => b.replace(/Lead.*becomes/, '前文如下所示').replace(/where \$c\$ is fixed\./, '其中 $c$ 是固定的。'));
  } });
  const u = pageUnit(1);
  const h = queueHarness(server, { pages: [u] });
  h.queue.add([u]);
  await settle(25);
  assert.equal(s1Calls, 2, 'broken stage-1 math retries once automatically');
  assert.equal(h.done[0].res.ok, true);
  assert.match(u.en, /\\tag\{7\}\$\$/, 'external (7) is canonicalized losslessly without extra stage-1 calls');
  const s2Req = server.translateBodies().find((b) => b.stage === 2);
  assert.match(s2Req.blocks[0], /\[\[MATH-1-1\]\]/, 'display math is shielded with a slot-scoped placeholder');
  assert.doesNotMatch(s2Req.blocks[0], /\$\$/);
  const exported = exportPdfMd([{ ...u, zh: h.done[0].res.zh }]);
  assert.equal((exported.md.match(/\\tag\{7\}|\(7\)/g) || []).length, 1);

  // Truncated stage 1 also retries once; persistent unclosed math fails stage 1 and is never cached.
  let truncCalls = 0;
  const badSrv = fakeServer({ translate: () => {
    truncCalls++;
    return jsonResponse({ results: [truncCalls === 1 ? { ok: false, error: 'truncated' } : { ok: true, text: broken }] });
  } });
  const ub = pageUnit(2);
  const hb = queueHarness(badSrv, { pages: [ub] });
  hb.queue.add([ub]);
  await settle(25);
  assert.equal(truncCalls, 2);
  assert.deepEqual(hb.done[0].res, { ok: false, stage: 1, error: 'unclosed_math' });
  assert.equal(badSrv.cacheBodies().some((b) => b.put), false);
});

test('stage-2 math gate: holds pure display equations verbatim, retries only corrupt math slots, never caches bad math', async () => {
  const s1 = [
    '@@B',
    english('First') + ' with $\\phi \\in \\mathbb{C}^n$.',
    '@@B',
    '$$E = mc^2$$ (2)',
    '@@B',
    'The second relation between the permutation matrices and the identity is written as',
    '@@B',
    '$$P Q^\\top = I$$ (3)',
    '@@B',
    'where $P$ is a permutation matrix and ' + english('Second'),
    '@@B',
    english('Third'),
  ].join('\n');
  let tries = 0;
  const server = fakeServer({ translate: (body) => {
    if (body.stage === 1) return jsonResponse({ results: [{ ok: true, text: s1 }] });
    tries++;
    if (tries === 1) {
      // Slot 1 corrupts \mathbb{C} -> \C; slot 3 drops its [[MATH-3-1]] placeholder; slot 4 is clean.
      return jsonResponse({ results: [{ ok: true, text: `@@1\n${ZH} $\\phi \\in \\C^n$。\n@@2\n${ZH} 丢失了公式。\n@@3\n${ZH}` }] });
    }
    // Retry fixes slot 1 (\mathbb{C}^n), but slot 3 still returns a cross-slot placeholder [[MATH-1-1]].
    return jsonResponse({ results: [{ ok: true, text: `@@1\n${ZH} $\\phi \\in \\mathbb{C}^n$。\n@@2\n${ZH}\n\n[[MATH-1-1]]\n\n其中 $P$ 是置换矩阵。` }] });
  } });
  const u = pageUnit(1);
  const h = queueHarness(server, { pages: [u] });
  h.queue.add([u]);
  await settle(30);
  const s2Calls = server.translateBodies().filter((b) => b.stage === 2);
  assert.equal(s2Calls.length, 2, 'bad slots are retried once');
  // Pure display equation block 2 ($$E = mc^2$$ (2)) was held verbatim and never sent to stage 2!
  assert.equal(s2Calls[0].blocks.length, 3, 'slots 1, 3, 4 sent; pure equation slot 2 held verbatim');
  assert.match(s2Calls[0].blocks[1], /\[\[MATH-3-1\]\]/);
  assert.equal(s2Calls[1].blocks.length, 2, 'only the two bad slots (1 and 3) are retried, clean slot 4 is untouched');
  const zhMap = parseZhBlocks(h.done[0].res.zh);
  assert.equal(zhMap.has(1), true, 'repaired slot 1 is kept');
  assert.equal(zhMap.get(2), '$$E = mc^2\n\\tag{2}$$', 'standalone display equation is held verbatim and normalized');
  assert.equal(zhMap.has(3), false, 'persistently broken math slot 3 is dropped and never cached');
  assert.equal(zhMap.get(4), ZH, 'clean slot 4 was kept from the first pass');
  const stored = JSON.parse(server.store.get(unitCacheKey(u)));
  assert.equal(parseZhBlocks(stored.zh).has(3), false);
  assert.doesNotMatch(stored.zh, /\\C\^n|\[\[MATH-/);

  // Manual retryBlock refuses a broken math reply and accepts a valid one.
  u.zh = h.done[0].res.zh;
  let blockMode = 'bad';
  const rSrv = fakeServer({ translate: () => jsonResponse({ results: [{ ok: true,
    text: blockMode === 'bad'
      ? `@@1\n${ZH}\n\n[[MATH-3-1]]\n\n[[MATH-3-1]]\n\n重复占位符`
      : `@@1\n第二个关系为\n\n[[MATH-3-1]]\n\n其中 $P$ 是置换矩阵，${ZH}` }] }) });
  const rh = queueHarness(rSrv, { pages: [u] });
  assert.equal(await rh.queue.retryBlock(u, 2), false, 'duplicate placeholder rejected on manual retry');
  assert.equal(parseZhBlocks(u.zh).has(3), false);
  blockMode = 'good';
  assert.equal(await rh.queue.retryBlock(u, 2), true);
  assert.match(parseZhBlocks(u.zh).get(3), /\\tag\{3\}\$\$/);

  // Direct cross-slot placeholder check: even when the slot's own token is present (or none is expected),
  // any foreign [[MATH-...]] token must be rejected as unknown_math_placeholder.
  const mask3 = maskDisplayMath('Lead\n\n$$a=b$$\n\nTail', 3);
  assert.equal(unmaskDisplayMath('前文\n\n[[MATH-3-1]]\n\n[[MATH-1-1]]\n\n后文', mask3).error, 'unknown_math_placeholder');
  assert.equal(unmaskDisplayMath('前文 [[MATH-9-1]] 后文', maskDisplayMath('No display math', 1)).error, 'unknown_math_placeholder');
});

test('a dropped closing $ is put back from the source, and nothing else is touched', () => {
  const src = 'One reading is $v = (v_1, \\dots, v_k)^\\top \\in \\mathbb{R}^k$, a value per sensor, for $v$ and $k$ on a $4 \\times 4$ grid.';
  const full = '一次读数是 $v = (v_1, \\dots, v_k)^\\top \\in \\mathbb{R}^k$，每个传感器一个值，$v$ 与 $k$ 位于 $4 \\times 4$ 网格。';
  for (const formula of ['\\mathbb{R}^k$', '$v$', '$k$', '4 \\times 4$']) {
    const at = full.indexOf(formula) + formula.length - 1;
    const broken = full.slice(0, at) + full.slice(at + 1);
    assert.equal(closeInlineMath(src, broken), full, formula);
  }
  // Without a space the open formula pairs with the next one's `$`; both come back.
  const tight = '读数 $v = (v_1, \\dots, v_k)^\\top \\in \\mathbb{R}^k，其中$v$，$k$ 固定';
  assert.equal(closeInlineMath(src, tight), tight.replace('^k，', '^k$，'));
  const row = '| 宽度 | $4 \\times 4 | $k$ |';
  assert.equal(closeInlineMath(src, row), '| 宽度 | $4 \\times 4$ | $k$ |');

  // Prices, escaped dollars, code, rewritten formulas and longer formulas stay as they are.
  const price = 'It costs $5 per run, or \\$5, set in `$HOME`, and $n$ is fixed.';
  for (const [source, text] of [
    [price, '每次 $5，或 \\$5，写在 `$HOME`，$n$ 固定。'],
    ['It costs $5 per run. Let $5$ and $n$ be prime.', '每次 $5，另有 $n$。'],
    [src, '一次读数是 $v = (v_1, \\ldots, v_k)^\\top，每个传感器一个值。'],
    [src, '其中 $v_1，以及 $k$。'],
    [src, '其中 $v \\in \\mathbb{R}，以及 $k$。'],
    [src, full],
  ]) assert.equal(closeInlineMath(source, text), text);

  assert.equal(mathStructureError(src, '其中 $v_1，以及 $k$。'), 'unclosed_inline_math');
  assert.equal(mathStructureError(src, '其中 v$，以及 $k$。'), 'unclosed_inline_math');
  assert.equal(mathStructureError(price, '每次 $5，或 \\$5，写在 `$HOME`，$n$ 固定。'), '');
  assert.equal(mathStructureError('It costs 5 dollars.', '价格为 $5。'), '');

  // Two lost closings pair up with each other and leave no loose `$`.
  assert.equal(closeInlineMath('Use $x$ and $y$.', '取 $x，$y。'), '取 $x$，$y$。');
  assert.equal(mathStructureError('Use $x$ and $y$.', '取 $x，$z。'), 'unclosed_inline_math');
  assert.equal(mathStructureError('Use $x$ and $y$.', '取 $x，y$。'), '', 'a merged formula lost no delimiter');
  assert.equal(mathStructureError('Let $3t$ be even.', '取 $2x。'), 'unclosed_inline_math');
  // A formula that is already there is not closed a second time, and `$50` is not the price `$5`.
  const sold = '取 $5$ 为底数；售价 $5。';
  assert.equal(closeInlineMath('Set $5$ as the base; it sells for 5 dollars.', sold), sold);
  assert.equal(closeInlineMath('It costs $50. Set $5$ as the base.', '价格 $50。取 $5 为底数。'), '价格 $50。取 $5$ 为底数。');
  // Code keeps its own dollars, before and after a formula.
  const code = '价格 $5，用 `$ignored $HOME`，令 $HOME$ 为常量。';
  assert.equal(closeInlineMath('It costs 5 dollars; see `$ignored $HOME` and use $HOME$.', code), code);
  assert.equal(closeInlineMath('Set $x$ in `a_b`.', '取 $x，见 `a_b`。'), '取 $x$，见 `a_b`。');
  // Compact table rows keep their cell count.
  const cells = closeInlineMath('| width | $4 \\times 4$ | $n$ |', '|宽度|$4 \\times 4|$n$|');
  assert.deepEqual(splitTableRow(cells), ['宽度', '$4 \\times 4$', '$n$']);

  // A cached page is matched block by block, so a price is not taken for another block's formula.
  const zh = '@@1\n第一项价格为 $5。\n@@2\n设 $5$ 为底数。';
  assert.equal(unpackEnv(packEnv({ en: '@@B\nThe first price is 5 dollars.\n@@B\nSet $5$ as the base.', zh })).stage2, zh);
});

test('a dropped closing $ is repaired without a request, live and from the cache; an unknown one is retried once', async () => {
  const en = `@@B\n${english('Alpha')} with $\\phi \\in \\mathbb{C}^n$, fixed.\n@@B\n${english('Beta')} with $x_1$, fixed.`;
  const good = `@@1\n${ZH} $\\phi \\in \\mathbb{C}^n$，固定。\n@@2\n${ZH} $x_1$，固定。`;
  const open = good.replace('^n$，', '^n，');
  const page = (first) => {
    let tries = 0;
    return fakeServer({ translate: (body) => {
      if (body.stage === 1) return jsonResponse({ results: [{ ok: true, text: en }] });
      tries++;
      return jsonResponse({ results: [{ ok: true, text: tries === 1 ? first : `@@1\n${ZH} $\\phi \\in \\mathbb{C}^n$，固定。` }] });
    } });
  };
  const run = async (server, u) => {
    const h = queueHarness(server, { pages: [u] });
    h.queue.add([u]);
    await settle(30);
    return h.done[0].res;
  };

  const live = page(open);
  const u1 = pageUnit(1);
  assert.equal((await run(live, u1)).zh, good);
  assert.deepEqual(live.translateBodies().map((b) => b.stage), [1, 2]);
  assert.equal(JSON.parse(live.store.get(unitCacheKey(u1))).zh, good, 'the repaired text is what gets stored');

  const cached = fakeServer({ translate: () => assert.fail('a repairable page needs no request') });
  const u2 = pageUnit(2);
  cached.store.set(unitCacheKey(u2), packEnv({ en, zh: open }));
  assert.equal((await run(cached, u2)).zh, good);
  assert.equal(unpackEnv(packEnv({ en, zh: open })).stage2, good);

  const rewritten = page(open.replace('\\phi', '\\varphi'));
  const res = await run(rewritten, pageUnit(3));
  const s2 = rewritten.translateBodies().filter((b) => b.stage === 2);
  assert.deepEqual(s2.map((b) => b.blocks.length), [2, 1], 'only the broken block is sent again');
  assert.equal(res.zh, good);
});

test('cache admission: bad cached EN triggers CAS delete and full rerun; bad cached ZH triggers CAS downgrade keeping EN', async () => {
  const goodEn = `@@B\n${english('Alpha')} with $\\phi \\in \\mathbb{C}^n$.`;
  const badZhEnv = packEnv({ en: goodEn, zh: `@@1\n${ZH} $\\phi \\in \\C^n$。` });
  const badEnEnv = JSON.stringify({ v: 6, s2v: 8, en: '@@B\n$$unclosed', zh: `@@1\n${ZH}`, ov: 0, ovt: '' });

  // Case 1: valid EN + corrupt ZH on server -> CAS downgrade to stage-1-only, re-runs stage 2 only.
  const srvZh = fakeServer({ translate: (body) => s2Reply(body, () => `${ZH} $\\phi \\in \\mathbb{C}^n$。`) });
  const u1 = pageUnit(1);
  const k1 = unitCacheKey(u1);
  srvZh.store.set(k1, badZhEnv);
  const h1 = queueHarness(srvZh, { pages: [u1] });
  h1.queue.add([u1]);
  await settle(25);
  assert.deepEqual(srvZh.translateBodies().map((b) => b.stage), [2], 'stage 1 is preserved, only stage 2 reruns');
  const rep1 = srvZh.cacheBodies().find((b) => b.replace);
  assert.equal(rep1.replace.k, k1);
  assert.equal(rep1.replace.expected, badZhEnv);
  assert.equal(JSON.parse(rep1.replace.v).zh, '', 'CAS downgrade strips only bad ZH');
  assert.equal(h1.done[0].res.ok, true);
  assert.match(h1.done[0].res.zh, /\\mathbb\{C\}\^n/);

  // Case 2: corrupt EN on server -> CAS delete (v: null), re-runs stage 1 + stage 2 without touching sibling key.
  const srvEn = fakeServer({ translate: (body) => (body.stage === 1
    ? jsonResponse({ results: [{ ok: true, text: goodEn }] })
    : s2Reply(body, () => `${ZH} $\\phi \\in \\mathbb{C}^n$。`)) });
  const u2 = pageUnit(2);
  const k2 = unitCacheKey(u2);
  srvEn.store.set(k2, badEnEnv);
  srvEn.store.set('sibling-key', packEnv({ en: goodEn, zh: `@@1\n${ZH} $\\phi \\in \\mathbb{C}^n$。` }));
  const h2 = queueHarness(srvEn, { pages: [u2] });
  h2.queue.add([u2]);
  await settle(25);
  assert.deepEqual(srvEn.translateBodies().map((b) => b.stage), [1, 2]);
  const rep2 = srvEn.cacheBodies().find((b) => b.replace);
  assert.deepEqual(rep2.replace, { k: k2, v: null, expected: badEnEnv, src: 'paper.pdf' });
  assert.equal(srvEn.store.has('sibling-key'), true, 'sibling cached pages stay untouched');
  assert.equal(h2.done[0].res.ok, true);
});
