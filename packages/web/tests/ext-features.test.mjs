import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { createApiClient, KeyedWriteQueue } from '../shared/api.js';
import {
  checkableProse, checkBlocksProse, createPdfCanvasRenderer, createTranslationCacheClient, unpackEnv,
} from '../translate/pipeline.js';
import { buildPushPayload, installNotificationHandlers, pickNotificationClient } from '../entries/worker-entry.js';

const turn = () => new Promise((resolve) => setImmediate(resolve));
const source = 'abcdefghij '.repeat(8).trim();
// Stage-1 output always carries the anchored @@B block separator; envelopes without it are refused.
const stage1 = `${source}\n@@B\nSecond block.`;
const envelope = (en, zh = '') => ({ v: 6, s2v: 8, en: en === source ? stage1 : en, zh, src: 'paper.pdf' });
const translated = '这是一段用来验证译文缓存的中文正文。';

function cacheHarness(post) {
  const queue = new KeyedWriteQueue();
  const calls = [];
  const api = createApiClient({ fetchImpl: async (path, request) => {
    assert.equal(path, '/api/tr/cache');
    const body = JSON.parse(request.body);
    calls.push(body);
    await post?.(body);
    return Response.json({ ok: true });
  } });
  return { queue, calls, cache: createTranslationCacheClient({ api, queue }) };
}

function writtenText(body) {
  return JSON.parse(body.put[0].v).zh;
}

test('Stage-1 and Stage-2 writes are FIFO for the same key, but other keys proceed', async () => {
  const slow = Promise.withResolvers();
  const { queue, calls, cache } = cacheHarness((body) =>
    body.put[0].k === 'page-1' && !writtenText(body) ? slow.promise : undefined);
  const earlier = cache.putPage('page-1', envelope(source));
  const later = cache.putPage('page-1', envelope(source, translated));
  await cache.putPage('page-2', envelope(source, translated));
  let drained = false;
  const drain = queue.drain('page-1').then(() => { drained = true; });
  await turn();
  assert.equal(drained, false);
  assert.deepEqual(calls.map((body) => [body.put[0].k, writtenText(body)]), [['page-1', ''], ['page-2', translated]]);
  slow.resolve();
  assert.equal((await earlier).ok, true);
  assert.equal((await later).ok, true);
  await drain;
  assert.equal(writtenText(calls[2]), translated);
});

test('cache maintenance drains old writes and holds new writes until after purge', async () => {
  const running = Promise.withResolvers();
  const purging = Promise.withResolvers();
  const { cache, calls } = cacheHarness((body) => body.purge ? purging.promise :
    body.put?.[0].k === 'old' ? running.promise : undefined);
  const prior = cache.putPage('old', envelope(source));
  const flushed = cache.flushBeforePurge('old');
  const purge = cache.purge('paper.pdf', ['old']);
  const next = cache.putPage('new', envelope(source));
  await turn();
  assert.deepEqual(calls.map(Object.keys), [['put']]);
  running.resolve();
  await flushed;
  assert.equal((await prior).ok, true);
  await turn();
  assert.deepEqual(calls[1], { purge: { src: 'paper.pdf', keys: ['old'] } });
  assert.equal(calls.length, 2);
  purging.resolve();
  assert.equal((await purge).ok, true);
  assert.equal((await next).ok, true);
  assert.equal(calls[2].put[0].k, 'new');
});

test('purge and pre-purge flush fence stale jobs, including puts waiting on maintenance', async () => {
  const purging = Promise.withResolvers();
  const { cache, calls } = cacheHarness((body) => body.purge && purging.promise);
  const { sourceGeneration: beforeFlush } = cache;
  await cache.flushBeforePurge();
  const { sourceGeneration: beforePurge } = cache;
  assert.ok(Number.isSafeInteger(beforeFlush));
  assert.equal(beforePurge, beforeFlush + 1);
  assert.equal((await cache.putPage('stale', envelope(source, translated), { sourceGen: beforeFlush })).error,
    'stale-source-generation');
  const first = cache.purge('paper.pdf');
  const { sourceGeneration: duringPurge } = cache;
  assert.equal(duringPurge, beforePurge + 1);
  assert.equal((await cache.putPage('stale', envelope(source, translated), { sourceGen: beforePurge })).error,
    'stale-source-generation');
  const waiting = cache.putPage('waiting', envelope(source, translated), { sourceGen: duringPurge });
  const second = cache.purge('paper.pdf');
  await turn();
  assert.deepEqual(calls.map(Object.keys), [['purge']]);
  purging.resolve();
  assert.equal((await first).ok, true);
  assert.equal((await waiting).error, 'stale-source-generation');
  assert.equal((await second).ok, true);
  assert.equal((await cache.putPage('stale', envelope(source), { sourceGen: beforePurge })).error, 'stale-source-generation');
  assert.equal((await cache.putPage('fresh', envelope(source, translated), { sourceGen: cache.sourceGeneration })).ok, true);
  assert.deepEqual(calls.map(Object.keys), [['purge'], ['purge'], ['put']]);
  assert.equal(calls[2].put[0].k, 'fresh');
});

test('reconcile requires nonempty keys and complete current-generation proof at dispatch', async () => {
  const slow = Promise.withResolvers();
  const { cache, calls } = cacheHarness((body) => body.put && slow.promise);
  const proof = { complete: true, sourceGen: cache.sourceGeneration };
  for (const keys of [[], [''], new Array(1), null]) {
    assert.equal((await cache.reconcile('paper.pdf', keys, proof)).kind, 'validation');
  }
  for (const invalid of [undefined, { complete: false, sourceGen: proof.sourceGen }, { complete: true },
    { complete: true, sourceGen: proof.sourceGen + 1 }]) {
    assert.equal((await cache.reconcile('paper.pdf', ['keep'], invalid)).kind, 'validation');
  }
  assert.equal(calls.length, 0);
  const write = cache.putPage('keep', envelope(source));
  const stale = cache.reconcile('paper.pdf', ['keep'], proof);
  await turn();
  assert.deepEqual(calls.map(Object.keys), [['put']]);
  const purge = cache.purge('paper.pdf');
  slow.resolve();
  await write;
  assert.equal((await stale).error, 'stale-source-generation');
  await purge;
  assert.equal((await cache.reconcile('paper.pdf', ['keep', 'keep'], { ...proof, sourceGen: cache.sourceGeneration })).ok, true);
  assert.deepEqual(calls.map(Object.keys), [['put'], ['purge'], ['reconcile']]);
  assert.deepEqual(calls[2], { reconcile: { src: 'paper.pdf', keys: ['keep'] } });
});

test('cache writes use the legacy envelope shape; stage-1-only writes carry the current s2v', async () => {
  const { cache, calls } = cacheHarness();
  assert.equal((await cache.putPage('page', envelope(source, translated))).ok, true);
  assert.equal((await cache.putPage('page', envelope(source))).ok, true);
  assert.deepEqual(calls.map(({ put: [item] }) => item.v), [
    JSON.stringify({ v: 6, s2v: 8, en: stage1, zh: translated, ov: 0, ovt: '' }),
    JSON.stringify({ v: 6, s2v: 8, en: stage1, zh: '', ov: 0, ovt: '' }),
  ]);
  assert.deepEqual(calls.map(({ put: [item] }) => item.src), ['paper.pdf', 'paper.pdf']);
  for (const raw of [{ v: 6, en: stage1 }, { ...envelope(source), s2v: 0 }, { ...envelope(source), en: source + ' no separator' }]) {
    assert.equal((await cache.putPage('page', raw)).kind, 'validation');
  }
  assert.equal((await cache.putPage('page', { ...envelope(source, translated), v: 1 })).error, 'envelope-version');
  assert.equal(calls.length, 2);
});

test('envelopes reject malformed and unversioned entries while retaining reusable Stage 1', () => {
  for (const raw of ['legacy data', '{', '[]', null, { en: source, zh: translated }, { v: 6, en: 8 }]) {
    assert.equal(unpackEnv(raw).valid, false);
  }
  assert.equal(unpackEnv({ v: 6, s2v: 8, en: source, zh: translated }).reason, 'bad-protocol');
  for (const s2v of [undefined, 9, '8', 6.5]) {
    const parsed = unpackEnv(JSON.stringify({ ...envelope(source, translated), s2v }));
    assert.equal(parsed.valid, true);
    assert.equal(parsed.stage1, stage1);
    assert.equal(parsed.stage2, '');
    assert.equal(parsed.reason, 'stage2-version');
  }
  // Older stage-2 versions are never reused: no compatibility reads of old data.
  for (const s2v of [5, 6]) assert.equal(unpackEnv({ ...envelope(source, translated), s2v }).reason, 'stage2-version');
  // The continued-sentence cut travels with the envelope; a malformed one is dropped.
  assert.deepEqual(unpackEnv({ ...envelope(source, translated), cut: [1, 5] }).cut, [1, 5]);
  assert.equal(unpackEnv({ ...envelope(source, translated), cut: [1, -1] }).cut, null);
  assert.equal(unpackEnv({ ...envelope(source, translated), en: `${source}\n@@EQ-CONT\n@@B\nx` }).stage1,
    `${source}\n[[EQ-CONT]]\n@@B\nx`);
  assert.equal(unpackEnv(envelope(source)).reason, 'stage1-only');
  assert.equal(unpackEnv({ ...envelope(source, translated), s2v: 0 }, { expectedS2Version: 0 }).reason, 'stage2-version');
  assert.equal(unpackEnv(envelope(source, 42)).reason, 'invalid-stage2');
  assert.equal(unpackEnv(envelope(source, translated)).stage2, translated);
  const unsupported = { ...envelope(source, translated), v: 1 };
  const rejected = unpackEnv(unsupported);
  assert.equal(rejected.valid, false);
  assert.equal(rejected.stage2, '');
  assert.equal(rejected.reason, 'envelope-version');
  assert.equal(unpackEnv(unsupported, { expectedS1Version: 1 }).stage2, translated);
  assert.equal(unpackEnv({ ...envelope(source, translated), s2v: 7 }, { expectedS2Version: 7 }).stage2, translated);
  // Version 7 numbered its slots the same way unless something stood between a cut sentence and its rest.
  const v7 = (blocks) => unpackEnv({ ...envelope(source, translated), en: `@@B\n${blocks.join('\n@@B\n')}`, s2v: 7 });
  const open = 'The long sentence that is interrupted here and goes on after the display is\n[[EQ-CONT]]';
  assert.equal(v7([source, '$$a=b$$', 'Another paragraph.']).stage2, translated);
  assert.equal(v7([source, open, '$$a=b$$', 'where a is the total.']).stage2, translated);
  assert.equal(v7([source, open, '$$a=b$$', '$$c=d$$', 'where a is the total.']).reason, 'stage2-version');
  assert.equal(v7([source, '$$\\text{Every box in the store room was counted twice } n > 2$$']).reason, 'stage2-version');
});

test('prose threshold ignores math and code; the cache client refuses non-current stage-2 versions', async () => {
  const excluded = ' $' + 'x'.repeat(100) + '$ \\(y\\) \\[zz\\] `literalCode` \n$$mathVariables$$\n```js\ncodeBlock\n```';
  assert.deepEqual(checkableProse('a'.repeat(79) + excluded, source), { checkable: false, echoed: false, asciiLetters: 79 });
  assert.deepEqual(checkableProse(source + excluded, source + excluded), { checkable: true, echoed: true, asciiLetters: 80 });
  assert.equal(checkableProse(source, translated).echoed, false);
  assert.deepEqual(checkableProse(`@@B\n# Heading\n@@EQ-CONT\n[[PAGE-CONT]] ${source}`, source),
    { checkable: true, echoed: true, asciiLetters: 80 });
  assert.equal(checkableProse('\\begin{align*}' + 'x'.repeat(90) + '\\end{align*}', '').asciiLetters, 0);
  const { cache, calls } = cacheHarness();
  assert.equal((await cache.putPage('page-1', { ...envelope(source), s2v: '8' })).kind, 'validation');
  for (const s2v of [5, 6]) assert.equal((await cache.putPage('page-1', { ...envelope(source), s2v })).kind, 'validation');
  assert.equal(calls.length, 0);
});

test('prose preserves currency passages, ignores opaque spans, and checks each block independently', () => {
  const currency = `$10 ${source} $20`;
  assert.deepEqual(checkableProse(currency, currency), { checkable: true, echoed: true, asciiLetters: 80 });
  assert.equal(checkableProse(`$x = y $20 ${source}`, source).asciiLetters, 82);
  assert.equal(checkableProse(`${source} costs $20`, `${translated} $y$ costs $20`).echoed, false);
  const code = `    ${'code'.repeat(50)}\n    ${'example'.repeat(50)}\n`;
  const math = `\\begin{alignat*}{2}\n    ${'latex'.repeat(60)}\n\\end{alignat*}`;
  assert.deepEqual(checkableProse(code + math, code + math), { checkable: false, echoed: false, asciiLetters: 0 });
  assert.equal(checkableProse(`${source}\n${code}${math}`, `${translated}\n${code}${math}`).echoed, false);
  const opaque = 'opaque'.repeat(50);
  const opaqueRanges = { source: [{ start: 5, end: opaque.length }, { start: 0, end: 20 }],
    target: [{ start: 0, end: opaque.length }] };
  assert.deepEqual(checkableProse(opaque + source, opaque + translated, { opaqueRanges }),
    { checkable: true, echoed: false, asciiLetters: 80 });
  const longTranslation = translated.repeat(20);
  assert.equal(checkableProse(`${source}\n${source}`, `${source}\n${longTranslation}`).echoed, false);
  assert.deepEqual(checkBlocksProse([{ srcText: source, zhText: source }, { srcText: source, zhText: longTranslation }]),
    { checkable: true, echoed: true, blocks: [
      { checkable: true, echoed: true, asciiLetters: 80 }, { checkable: true, echoed: false, asciiLetters: 80 },
    ] });
});

test('PDF renderer shares pending work by profile and disposes stale results after a document switch', async () => {
  const stale = Promise.withResolvers();
  const current = Promise.withResolvers();
  const canvas = { width: 850, height: 1100 };
  const screenshot = { width: 1700, height: 2200 };
  const calls = [];
  const renderer = createPdfCanvasRenderer({ renderPage(job) {
    calls.push(job);
    if (job.document === 'old') return stale.promise;
    return job.renderText ? screenshot : current.promise;
  } });
  assert.equal(await renderer.renderPageCanvas(1), null);
  assert.equal(renderer.setDocument('old'), 1);
  const first = renderer.renderPageCanvas(1);
  assert.equal(first, renderer.renderPageCanvas(1));
  await turn();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].width, 850);
  assert.equal(calls[0].renderText, false);
  assert.equal(renderer.setDocument('new'), 2);
  assert.equal(calls[0].signal.aborted, true);
  const fresh = renderer.renderPageCanvas(1);
  assert.notEqual(fresh, first);
  assert.equal(await renderer.renderPageCanvas(1, { width: 1700, renderText: true }), screenshot);
  assert.equal(calls[2].width, 1700);
  assert.equal(calls[2].renderText, true);
  stale.resolve(canvas);
  assert.equal(await first, null);
  assert.deepEqual(canvas, { width: 0, height: 0 });
  assert.equal(renderer.renderPageCanvas(1), fresh);
  current.resolve({ width: 850, height: 900 });
  assert.deepEqual(await fresh, { width: 850, height: 900 });
  assert.equal(calls.length, 3);
});

test('PDF result is fenced through final settlement when the document switches in a microtask', async () => {
  const rendered = Promise.withResolvers();
  const canvas = { width: 850, height: 900 };
  const renderer = createPdfCanvasRenderer({ renderPage: () => rendered.promise });
  renderer.setDocument('old');
  const pending = renderer.renderPageCanvas(1);
  await turn();
  rendered.resolve(canvas);
  queueMicrotask(() => renderer.setDocument('new'));
  assert.equal(await pending, null);
  assert.deepEqual(canvas, { width: 0, height: 0 });
});

test('PDF render cap is per profile, including pending work spanning a document change', async () => {
  const started = [];
  const renderer = createPdfCanvasRenderer({ maxConcurrency: 1, renderPage(job) {
    const work = Promise.withResolvers();
    started.push({ ...job, ...work });
    return work.promise;
  } });
  renderer.setDocument('old');
  const first = renderer.renderPageCanvas(1);
  const waiting = renderer.renderPageCanvas(2);
  assert.equal(renderer.renderPageCanvas(2), waiting);
  const screenshot = renderer.renderPageCanvas(1, { width: 1700, renderText: true });
  await turn();
  assert.deepEqual(started.map(({ pageNumber, width }) => [pageNumber, width]), [[1, 850], [1, 1700]]);
  renderer.setDocument('new');
  assert.equal(await waiting, null);
  const next = renderer.renderPageCanvas(3);
  await turn();
  assert.equal(started.length, 2);
  started[0].resolve({ width: 850, height: 1000 });
  assert.equal(await first, null);
  const shot = { width: 1700, height: 2000 };
  started[1].resolve(shot);
  assert.equal(await screenshot, null);
  assert.deepEqual(shot, { width: 0, height: 0 });
  assert.deepEqual(started.map(({ document, pageNumber }) => [document, pageNumber]), [['old', 1], ['old', 1], ['new', 3]]);
  const failure = new Error('PDF page unavailable');
  started[2].reject(failure);
  await assert.rejects(next, (error) => error === failure);
});

test('notification intent prefers visible main windows, then hidden main, over detached and login', () => {
  const targetUrl = 'https://workspace.example.test/';
  const clients = [
    { id: 'foreign', url: 'https://foreign.example.test/', visibilityState: 'visible' },
    { id: 'unrelated', url: `${targetUrl}preview/document`, visibilityState: 'visible' },
    { id: 'login', url: `${targetUrl}login/`, visibilityState: 'visible' },
    { id: 'pop', url: `${targetUrl}?pop=1`, visibilityState: 'visible' },
    { id: 'win', url: `${targetUrl}?win=code`, visibilityState: 'visible' },
    { id: 'hidden-main', url: targetUrl, visibilityState: 'hidden' },
    { id: 'visible-main', url: targetUrl, visibilityState: 'visible' },
  ];
  assert.deepEqual(pickNotificationClient(clients, { targetUrl }), { action: 'focus', clientId: 'visible-main', passive: true });
  assert.deepEqual(pickNotificationClient(clients.slice(0, -1), { targetUrl }), { action: 'focus', clientId: 'hidden-main', passive: true });
  assert.deepEqual(pickNotificationClient(clients.slice(0, 2), { targetUrl }), { action: 'open', clientId: null, passive: true });
  assert.doesNotMatch(readFileSync(new URL('../entries/worker-entry.js', import.meta.url), 'utf8'), /(?:\bimport\b.*terminal|\/ws\b)/);
});

test('push fallback stays visible and click dispatch carries passive intent on both paths', async () => {
  const fallback = { title: 'Workspace', body: 'A task needs attention.', tag: 'workspace-bell', data: {} };
  for (const event of [null, '', '{', 'null', '[]', { data: { json: () => JSON.parse('{') } }]) {
    assert.deepEqual(buildPushPayload(event), fallback);
  }
  assert.deepEqual(buildPushPayload('{"title":"Done","body":"Tests passed","tag":"project","data":{"url":"/"}}'),
    { title: 'Done', body: 'Tests passed', tag: 'project', data: { url: '/' } });
  const effects = [];
  const home = 'https://workspace.example.test/';
  const client = { id: 'main', url: home, visibilityState: 'visible',
    postMessage: (intent) => effects.push(intent), focus: () => effects.push('focused') };
  let clients = [client];
  const events = new Map();
  const scope = {
    addEventListener: (name, listener) => events.set(name, listener),
    registration: { scope: home, showNotification: (title, options) => effects.push({ title, ...options }) },
    clients: { matchAll: async () => clients, openWindow: (url) => effects.push(url) },
  };
  const dispatch = async (type, props) => {
    let result;
    events.get(type)({ ...props, waitUntil: (promise) => { result = promise; } });
    await result;
  };
  installNotificationHandlers(scope);
  await dispatch('push');
  const notification = { close: () => effects.push('closed'), data: { url: 'https://foreign.example.test/' } };
  await dispatch('notificationclick', { notification });
  clients = [{ ...client, postMessage: () => {}, focus: async () => {
    effects.push('focus rejected');
    throw new Error('Window closed');
  } }];
  notification.data.url = '/?keep=1';
  await dispatch('notificationclick', { notification });
  clients = [];
  notification.data.url = 'https://foreign.example.test/';
  await dispatch('notificationclick', { notification });
  notification.data.url = '/api/unrelated';
  await dispatch('notificationclick', { notification });
  const shownFallback = { ...fallback, icon: '/static/icon-192.png', badge: '/static/icon-192.png', renotify: true };
  assert.deepEqual(effects, [shownFallback, 'closed', { type: 'notification_click', passive: true }, 'focused',
    'closed', 'focus rejected', `${home}?keep=1&passive=1`,
    'closed', `${home}?passive=1`, 'closed', `${home}?passive=1`]);
  scope.registration.showNotification = (title, options) => {
    if ('data' in options) return Promise.reject(new Error('Notification options unsupported'));
    effects.push({ title, ...options });
  };
  await dispatch('push');
  assert.deepEqual(effects.at(-1), { title: fallback.title, body: fallback.body });
});

test('vendor manifest records every audited digest, replayable IME patch, and WebGL removal gate', () => {
  const { schemaVersion, assets } = JSON.parse(readFileSync(new URL('../vendor/manifest.json', import.meta.url), 'utf8'));
  assert.equal(schemaVersion, 1);
  assert.equal(Object.keys(assets).length, 51);
  for (const name of ['jsxgraphcore.js', 'jsxgraph.LICENSE']) {
    assert.equal(assets[name]?.package, 'jsxgraph');
    assert.equal(assets[name]?.version, '1.14.4');
  }
  for (const asset of Object.values(assets)) {
    assert.match(asset.sha256, /^[0-9a-f]{64}$/);
    assert.ok(Number.isSafeInteger(asset.bytes) && asset.bytes > 0);
  }
  const xterm = assets['xterm.js'];
  assert.equal(xterm.sha256, '8470ca49d2e232bf5986fc8fa54c04d5ec469cc4d78b6efcad2d55098a6713a5');
  assert.deepEqual(xterm.patches.map(({ id, byteDelta }) => [id, byteDelta]),
    [['P1', 54], ['P2', 128], ['P3', 159], ['P4', 358], ['P5', 305], ['P6', 65], ['P7', 26]]);
  let bytes = xterm.upstream.bytes;
  for (const patch of xterm.patches) {
    assert.ok(patch.removeWhen.upstream && patch.removeWhen.device);
    assert.equal(patch.edits.reduce((sum, edit) => sum + Buffer.byteLength(edit.to) - Buffer.byteLength(edit.from), 0), patch.byteDelta);
    bytes += patch.byteDelta;
    if (patch.id === xterm.intermediate.throughPatch) assert.equal(bytes, xterm.intermediate.bytes);
  }
  assert.equal(bytes, xterm.bytes);
  const webgl = assets['addon-webgl.js'];
  assert.equal(webgl.version, '0.20.0-beta.300');
  assert.equal(webgl.upstream.pullRequest, 5883);
  assert.match(webgl.removeWhen.device, /actual atlas merges/);
  assert.deepEqual(['pdf.mjs', 'markdown-it.min.js', 'katex.min.js', 'mermaid.min.js', 'unified-latex.min.js', 'mathsplit.min.js', 'mathlive.min.mjs']
    .map((name) => assets[name].version), ['4.10.38', '15.0.2', '0.18.1', '12.3.0', '1.8.4', '0.18.1', '0.111.4']);
  assert.equal(assets['mathlive.min.mjs'].sha256, 'd2baa5ce0b8b6f75f3dc337085d5fbe0e376671768e982134ceb52fde760aa60');
  assert.equal(assets['mathlive.LICENSE'].sha256, '3caebd18611959ca725ab976a004d408017eb1d7093d6c9b9b09c5a4790eaff8');
  for (const key of [
    'terminal-fonts.css',
    'fonts/SarasaTermSC.LICENSE',
    'fonts/SarasaTermSC-Regular-latin.woff2',
    'fonts/SarasaTermSC-Regular-cjk-common.woff2',
    'fonts/SarasaTermSC-Regular-cjk-ext.woff2',
    'fonts/SarasaTermSC-Bold-latin.woff2',
    'fonts/SarasaTermSC-Bold-cjk-common.woff2',
    'fonts/SarasaTermSC-Bold-cjk-ext.woff2',
  ]) {
    assert.equal(assets[key]?.package, 'sarasa-gothic');
    assert.equal(assets[key]?.version, '1.0.44');
    assert.equal(assets[key]?.license, 'OFL-1.1');
  }
});
