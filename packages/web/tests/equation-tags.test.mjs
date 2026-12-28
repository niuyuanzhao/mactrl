import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';
import { displayMathTag, inspectMath, normalizeMath, stageOneMathError } from '../shared/md-rules.js';
import { CACHE_VERSION, packEnv, unpackEnv } from '../translate/cache.js';
import { backfillEquationLabels, extractEquationLabels } from '../translate/pdf-extract.js';
import { createTranslationQueue, unitCacheKey } from '../translate/queue.js';
import { composePage, maskDisplayMath, unmaskDisplayMath } from '../translate/stages.js';
import { buildPdfUnits } from '../translate/units.js';

const katex = createRequire(import.meta.url)('../vendor/dist/katex.min.js');
const tags = (s) => inspectMath(s).spans.filter((m) => m.display).map((m) => displayMathTag(m.tex)?.label ?? null);
const page = (...blocks) => `@@B\n${blocks.join('\n@@B\n')}`;
const viewport = { width: 612, height: 792 };
const item = (str, x, y, width) => ({ str, width, height: 10, transform: [10, 0, 0, 10, x, y] });

function sampleTc() {
  return { items: [
    item('These invented observations provide the first reading anchor.', 100, 710, 407),
    item('m = n + 4', 268, 687, 70), item('054', 53, 687, 15), // deliberately not numbered
    item('Only the next expression is measured at the midpoint.', 100, 656, 407),
    item('p = q + 2', 268, 634, 70), item('(A.1)', 482, 634, 25),
    item('The final expression follows the changed reading conditions.', 100, 609, 407),
    item('(S1)', 100, 585, 19), item('r = s + 3', 268, 585, 70),
    item('All three expressions use some unusual invented variables.', 100, 550, 407),
    item('An inline citation is attached to this text', 100, 522, 376), item('(2022)', 479, 522, 28),
    item('First row', 170, 480, 40), item('0.87', 330, 480, 18), item('(4)', 492, 480, 15),
    item('Second row', 170, 467, 56), item('0.91', 330, 467, 18), item('(5)', 492, 467, 15),
    item('Third row', 170, 454, 42), item('(a)', 492, 454, 15),
  ] };
}

const mixed = page(
  'These invented observations provide the first reading anchor.', '$$m=n+4$$',
  'Only the next expression is measured at the midpoint.', '$$p=q+2$$',
  'The final expression follows the changed reading conditions.', '$$r=s+3$$',
  'All three expressions use some unusual invented variables.',
);

test('trailing display labels share the validation and rendering rule, without changing formula arguments', () => {
  const source = [
    String.raw`$$a+b=c\quad (3)$$`, String.raw`$$a=b\qquad (2a)$$`, '$$c=d$$ (A.1)',
    String.raw`$$e=f\hspace{1em}(S1)$$`, String.raw`$$g=h\tag{3.2}$$`, String.raw`$$f(x) + g(0)$$`,
    String.raw`$$a = f\, (0)$$`, String.raw`$$a = \quad (3)$$`, String.raw`$$\mathbb{R}^n\quad\text{(for all }n\text{)}$$`,
    String.raw`$$a=b\quad (side note)$$`, '```tex\n$$x=y\\quad (4)$$\n```',
  ].join('\n\n');
  const normalized = normalizeMath(source);
  assert.deepEqual(tags(source), ['3', '2a', 'A.1', 'S1', '3.2', null, null, null, null, null]);
  assert.deepEqual(tags(normalized), tags(source));
  assert.equal(normalizeMath(normalized), normalized);
  assert.match(normalized, /```tex\n\$\$x=y\\quad \(4\)\$\$/);
  assert.equal(stageOneMathError(normalized, { validateTex: (tex, displayMode) => {
    try { katex.renderToString(tex, { displayMode, throwOnError: true }); return ''; }
    catch (err) { return err.message; }
  } }), '');
  const html = katex.renderToString(inspectMath(source).spans[0].tex, { displayMode: true });
  assert.match(html.match(/class="katex-tag"[\s\S]*/)[0].replace(/<[^>]+>/g, ''), /\(3\)/);
});

test('PDF text-layer extraction separates margin tags from prose, line numbers and table cells', () => {
  const labels = extractEquationLabels(sampleTc(), viewport);
  assert.deepEqual(labels.map(({ label, x, y }) => [label, x, y]), [['A.1', 482, 634], ['S1', 100, 585]]);
  assert.match(labels[0].formula, /p = q \+ 2/);
  assert.match(labels[0].before, /measured at the midpoint/);
  assert.match(labels[0].after, /follows the changed reading conditions/);
  const repaired = backfillEquationLabels(mixed, labels);
  assert.deepEqual(tags(repaired), [null, 'A.1', 'S1']);
  assert.equal(backfillEquationLabels(repaired, labels), repaired);
  const existing = mixed.replace('$$p=q+2$$', () => '$$p=q+2\\tag{A.1}$$');
  assert.deepEqual(tags(backfillEquationLabels(existing, labels)), [null, 'A.1', 'S1']);
  const conflict = mixed.replace('$$p=q+2$$', () => '$$p=q+2\\tag{Custom}$$');
  assert.deepEqual(tags(backfillEquationLabels(conflict, labels)), [null, 'Custom', 'S1']);
});

test('matching does not infer by count or pick a repeated formula without anchors', () => {
  const source = page('$$v=t$$', '$$v=t$$', '$$d=e$$');
  const labels = [{ label: '1', formula: 'v=t' }, { label: '2', formula: 'unknown' }, { label: '3', formula: 'd=e' }];
  assert.deepEqual(tags(backfillEquationLabels(source, labels)), [null, null, '3']);
  const first = page(String.raw`$$z=\sum_i u_i + v_i$$`, 'New readers see a different example before the next display.', '$$d=e$$');
  const edge = [{ label: '1', formula: 'z = ∑\nv + 1', after: 'New readers see a different example' }, { label: '2', formula: 'd=e' }];
  assert.deepEqual(tags(backfillEquationLabels(first, edge)), ['1', '2']);
  assert.deepEqual(tags(backfillEquationLabels(first.replace('\\sum_i u_i + v_i', 'u'), edge)), [null, '2']);
});

test('old envelopes keep their version and Stage-2 slots; painting restores tagged source displays', () => {
  const en = page('The modeled output is defined as\n[[EQ-CONT]]', '$$u = v$$', 'when the daily reading ends.');
  const raw = packEnv({ en, zh: '@@1\n当日读数结束时，模型的输出定义为\n\n$$u = v$$' });
  const labels = [{ label: '2a', formula: 'u = v' }];
  const old = unpackEnv(raw);
  const loaded = unpackEnv(raw, { equationLabels: labels });
  assert.equal(loaded.version, CACHE_VERSION);
  assert.equal(loaded.reason, null);
  assert.equal(loaded.stage2, old.stage2);
  assert.deepEqual(tags(loaded.stage1), ['2a']);
  const u = { page: 1, refplan: [], en: loaded.stage1 };
  const painted = composePage([u], u, { en: loaded.stage1, zh: loaded.stage2 });
  assert.equal(painted.status, 'ok');
  assert.deepEqual(tags(painted.merged[0].md), ['2a']);
  assert.deepEqual(tags(painted.merged[0].en), ['2a']);
  const masked = maskDisplayMath(painted.merged[0].en, 1);
  assert.deepEqual(unmaskDisplayMath(masked.text, masked), { ok: true, error: '', text: painted.merged[0].en });
});

test('PDF units carry equation evidence without changing the page key; fresh and cached queue paths use it', async () => {
  const oldPdf = sampleTc();
  const pdf = { numPages: 1, getPage: async () => ({ getViewport: () => viewport, getTextContent: async () => oldPdf }) };
  const [unit] = await buildPdfUnits({ pdfDoc: pdf, pageImage: async () => 'jpeg' });
  assert.deepEqual(unit.equationLabels.map((l) => l.label), ['A.1', 'S1']);
  assert.equal(unitCacheKey(unit), unitCacheKey({ ckey: unit.ckey }));
  const en = page('$$u = v$$');
  for (const kind of ['fresh', 'local', 'server']) {
    const u = { ...unit, equationLabels: [{ label: '3.2', formula: 'u=v' }] };
    const raw = packEnv({ en, zh: '@@1\n$$u = v$$' });
    let calls = 0;
    const stored = [];
    await new Promise((resolve, reject) => {
      createTranslationQueue({ mode: 'page', pages: () => [u],
        api: { postJson: async () => {
          calls++;
          return { ok: true, data: { results: [{ ok: true, text: en }] } };
        } },
        cache: { sourceGeneration: 0, getLocal: () => kind === 'local' ? raw : null,
          fetchServer: async () => kind === 'server' ? { [unitCacheKey(u)]: raw } : {},
          putPage: (_, env) => stored.push(env) },
        onDone: (_, result) => {
          try {
            assert.equal(result.ok, true);
            assert.deepEqual(tags(result.en), ['3.2']);
            assert.equal(calls, kind === 'fresh' ? 1 : 0);
            if (kind === 'fresh') assert.deepEqual(stored.map((raw) => tags(unpackEnv(raw).stage1)), [['3.2'], ['3.2']]);
            else assert.equal(stored.length, 0);
            resolve();
          } catch (error) { reject(error); }
        },
      }).add([u]);
    });
  }
});
