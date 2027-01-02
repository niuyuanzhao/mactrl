// Reading-position sync, open-files strip, isolated-frame protocol, popout and frame helper parity
// tests against the legacy wire protocol (POST /api/read, GET /api/read/watch unnamed data frames,
// /api/preview/open, framehelper {ws:'fh'} messages, BroadcastChannel 'ws-pop').
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import {
  POPOUT_CHANNEL, createPreviewPopout, isPopoutWindow, popBackPos,
} from '../preview/popout.js';
import {
  createFakeDocument, createFakeEventSource, createFakeStorage, createFakeTimers, createFakeWindow, findAll,
  jsonResponse, tick,
} from './helpers/fake-dom.mjs';
import { createPreviewReloadController, validateFrameMessage } from '../preview/reload.js';
import { createFrameChannel } from '../preview/reading-frame.js';
import { createReadingGeometry, looseKey } from '../preview/reading-geometry.js';
import { createReadingSync, readRel } from '../preview/reading.js';
import { createOpenFilesController, pvPath } from '../preview/open-files.js';
import { wireReadingSurface } from '../preview/reading-surface.js';
import { mountFilesPreviewView } from '../views/files-preview-view.js';
import { createFileBrowser } from '../files/browser.js';
import { createApiClient } from '../shared/api.js';
import { applyMarkToFlow, placeFlow, placeFlowSig, readFlowMark } from '../translate/anchor.js';

const okReply = (data) => ({ ok: true, kind: 'ok', status: 200, data, error: null });
const drain = async (rounds = 24) => { for (let i = 0; i < rounds; i++) await tick(); };
const P = (page, rel = 0.5) => ({ v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page, rel } });

/* ── validateFrameMessage: exactly the legacy framehelper messages ───────────────────────── */

test('frame messages: every legacy framehelper message projects only its own fields', () => {
  const source = {};
  const opts = { expectedSource: source, expectedGeneration: 2, readyGeneration: 2 };
  const ev = (data, extra = {}) => ({ source, origin: 'null', data: { ws: 'fh', ...data }, ...extra });
  const rect = { left: 1, top: 2, right: 3, bottom: 4, width: 2, height: 2 };
  for (const [data, fields] of [
    [{ t: 'ready', blocks: 3, extra: 1 }, { blocks: 3 }],
    [{ t: 'pos', b: 4, rel: 1.5, sig: 'x'.repeat(200), source: 'user' }, { b: 4, rel: 1, sig: 'x'.repeat(120), source: 'user' }],
    [{ t: 'pos', b: 0 }, { b: 0, rel: 0, sig: '', source: 'prog' }],
    [{ t: 'gesture', b: 9 }, {}],
    [{ t: 'goto_ack', id: 3, ok: 'yes' }, { id: 3, ok: false }],
    [{ t: 'ext', url: 'https://example.test/a' }, { url: 'https://example.test/a' }],
    [{ t: 'open', rel: 'chapter/2.html' }, { rel: 'chapter/2.html' }],
    [{ t: 'sel', text: 'picked words', rect: { ...rect, extra: 9 } }, { text: 'picked words', rect }],
    [{ t: 'selclear' }, {}],
    [{ t: 'boxstart', x: 1, y: 2 }, { x: 1, y: 2 }],
    [{ t: 'boxtext_res', id: 'b1', text: 'abc' }, { id: 'b1', text: 'abc' }],
  ]) {
    assert.deepEqual(validateFrameMessage(ev(data), opts),
      { valid: true, payload: { t: data.t, generation: 2, ...fields }, reason: null }, data.t);
  }
  const ready = ev({ t: 'ready', blocks: 1 });
  assert.equal(validateFrameMessage(ready, { ...opts, readyGeneration: null }).valid, true, 'ready opens the fence');
  assert.equal(validateFrameMessage({ ...ready, source: {} }, opts).reason, 'wrong_source');
  assert.equal(validateFrameMessage(ready, { ...opts, expectedSource: null }).reason, 'wrong_source');
  // The frame is opaque-origin: even the workspace origin is refused (negative control for a lax origin check).
  for (const origin of ['https://workspace.example.test', '', undefined]) {
    assert.equal(validateFrameMessage({ ...ready, origin }, opts).reason, 'wrong_origin');
  }
  for (const data of [null, [], { ws: 'other', t: 'ready', blocks: 1 }, { ws: 'fh', t: 'navigate' },
    Object.assign(Object.create({ t: 'ready', blocks: 1 }), { ws: 'fh' })]) {
    assert.equal(validateFrameMessage({ source, origin: 'null', data }, opts).reason, 'invalid_payload');
  }
  for (const data of [{ t: 'pos', b: -1 }, { t: 'pos', b: 1.5 }, { t: 'pos', b: 1, rel: NaN }, { t: 'pos', b: 1, sig: 5 },
    { t: 'goto_ack', id: 0, ok: true }, { t: 'ext', url: 'javascript:alert(1)' }, { t: 'open', rel: 'mailto:x' },
    { t: 'open', rel: '' }, { t: 'sel', text: '  ' }, { t: 'sel', text: 'ok', rect: { left: '1' } },
    { t: 'boxstart', x: 1 }, { t: 'boxtext_res', id: {} }, { t: 'ready' }]) {
    assert.equal(validateFrameMessage(ev(data), opts).reason, 'invalid_payload', JSON.stringify(data));
  }
  // Generation fence: a late message from the previous document in the same frame is refused.
  const late = ev({ t: 'pos', b: 1, rel: 0, sig: 'late', source: 'user' });
  assert.equal(validateFrameMessage(late, { ...opts, readyGeneration: 1 }).reason, 'not_ready');
  assert.equal(validateFrameMessage(late, { ...opts, readyGeneration: null }).reason, 'not_ready');
  assert.equal(validateFrameMessage(late, opts).valid, true);
  for (const expectedGeneration of [-1, '2', 1.5]) {
    assert.equal(validateFrameMessage(ready, { ...opts, expectedGeneration }).reason, 'wrong_generation');
  }
});

test('frame channel: binds to the frame generation, needs ready, acks navigation, and resolves links', async () => {
  const doc = createFakeDocument();
  const frame = doc.createElement('iframe');
  const posted = [];
  frame.setAttribute('data-generation', '3');
  frame.contentWindow = { postMessage: (data, origin) => posted.push([data, origin]) };
  const clock = createFakeTimers();
  const seen = { ready: 0, pos: [], gestures: 0, opens: [], ext: [], sel: [] };
  const channel = createFrameChannel({
    getFrame: () => frame, getDocumentRel: () => 'books/ch1/index.html', timers: clock, now: () => clock.now,
    onReady: () => seen.ready++, onPosition: (pos, source) => seen.pos.push([pos, source]),
    onGesture: () => seen.gestures++, onOpenLink: (rel, name) => seen.opens.push([rel, name]),
    onExternal: (url) => seen.ext.push(url), onSelection: (m) => seen.sel.push(m.t),
  });
  const msg = (data, extra = {}) => ({ source: frame.contentWindow, origin: 'null', data: { ws: 'fh', ...data }, ...extra });
  assert.equal(channel.handleMessage(msg({ t: 'pos', b: 1, rel: 0.5, sig: 's', source: 'user' })), false,
    'positions before ready are dropped');
  assert.equal(channel.handleMessage(msg({ t: 'ready', blocks: 4 }, { origin: 'https://workspace.example.test' })), false);
  assert.equal(channel.handleMessage(msg({ t: 'ready', blocks: 4 }, { source: {} })), false);
  assert.equal(channel.ready, false);
  assert.equal(channel.handleMessage(msg({ t: 'ready', blocks: 4 })), true);
  assert.deepEqual(posted, [[{ ws: 'fh', t: 'measure' }, '*']]);
  assert.equal(channel.ready, true);
  channel.handleMessage(msg({ t: 'pos', b: 2, rel: 0.25, sig: 'Section two', source: 'user' }));
  assert.deepEqual(channel.position, { b: 2, rel: 0.25, sig: 'Section two' });
  assert.equal(seen.pos.at(-1)[1], 'user');
  channel.handleMessage(msg({ t: 'gesture' }));
  assert.equal(seen.gestures, 1);

  const going = channel.goto({ b: 5, rel: 0.1 });
  assert.deepEqual(posted.at(-1), [{ ws: 'fh', t: 'goto', id: 1, b: 5, rel: 0.1 }, '*']);
  channel.handleMessage(msg({ t: 'goto_ack', id: 1, ok: true }));
  assert.equal(await going, true);
  const lost = channel.goto({ sig: 'Section nine', rel: 0 });
  assert.deepEqual(posted.at(-1)[0], { ws: 'fh', t: 'goto', id: 2, sig: 'Section nine', rel: 0 });
  clock.advance(999);
  channel.handleMessage(msg({ t: 'goto_ack', id: 99, ok: true }));
  clock.advance(1);
  assert.equal(await lost, false, 'an unacknowledged goto times out after 1 s');

  channel.handleMessage(msg({ t: 'open', rel: '../ch2/index.html#top' }));
  channel.handleMessage(msg({ t: 'open', rel: 'other.html' }));
  assert.deepEqual(seen.opens, [['books/ch2/index.html', 'index.html']], 'one link open per 2 s');
  clock.advance(2000);
  channel.handleMessage(msg({ t: 'open', rel: 'other.html' }));
  assert.deepEqual(seen.opens.at(-1), ['books/ch1/other.html', 'other.html']);
  channel.handleMessage(msg({ t: 'ext', url: 'https://example.test/' }));
  channel.handleMessage(msg({ t: 'ext', url: 'https://spam.example.test/' }));
  channel.handleMessage(msg({ t: 'ext', url: 'javascript:alert(1)' }));
  assert.deepEqual(seen.ext, ['https://example.test/'], 'ext messages are throttled per 2 s');
  clock.advance(2000);
  channel.handleMessage(msg({ t: 'ext', url: 'https://after.example.test/' }));
  assert.deepEqual(seen.ext, ['https://example.test/', 'https://after.example.test/']);
  channel.handleMessage(msg({ t: 'sel', text: 'picked words', rect: { left: 1, top: 2, width: 3, height: 4 } }));
  assert.deepEqual(seen.sel, ['sel']);

  // A new document in the same frame: the previous ready no longer counts and late messages are fenced.
  frame.setAttribute('data-generation', '4');
  assert.equal(channel.ready, false);
  assert.equal(channel.position, null);
  assert.equal(await channel.goto({ b: 1 }), false);
  assert.equal(channel.handleMessage(msg({ t: 'pos', b: 7, rel: 0, sig: 'late', source: 'user' })), false);
  assert.equal(channel.handleMessage(msg({ t: 'ready', blocks: 2 })), true);
  assert.equal(channel.ready, true);
  channel.dispose();
  assert.equal(channel.ready, false);
  assert.equal(channel.handleMessage(msg({ t: 'ready', blocks: 2 })), false);
});

/* ── reading sync state machine (legacy rp*) ─────────────────────────────────────────── */

function readingSurface(over = {}) {
  const st = {
    view: 'pdf', shown: true, geometry: true, loaded: true, snap: P(2), lightOk: true, crossOk: false,
    light: [], cross: [], holds: [], target: { id: 'scroll-box' }, busy: false, hidden: false, ...over,
  };
  const adapter = {
    kind: () => st.view,
    box: () => st.target,
    visible: () => st.shown,
    hasGeometry: () => st.shown && st.geometry,
    loaded: () => st.loaded,
    snapshot: () => (st.shown && st.geometry && st.loaded ? structuredClone(st.snap) : null),
    applyLight: async (pos) => { st.light.push(structuredClone(pos)); return st.lightOk; },
    applyCross: async (pos) => { st.cross.push(structuredClone(pos)); return st.crossOk; },
    viewStamp: () => st.view,
    isScrollTarget: (target) => target === st.target,
    pageHidden: () => st.hidden,
    busy: () => st.busy,
    setHold: (on) => st.holds.push(on),
  };
  return { st, adapter };
}

function readingHarness(t, {
  control = null,
  open = { pos: P(4), t: 10, doc: 'D1', ver: 'v1', meta: 'm1' }, onPost = null, surface = {}, followIdleMs,
  storage = null, openFiles = null,
} = {}) {
  const clock = createFakeTimers();
  const posts = [];
  const sources = [];
  const notes = [];
  const replies = {
    open, peek: open, save: () => ({ ok: true, t: 11, doc: 'D1' }), last: { rel: null }, close: { ok: true }, trace: { ok: true },
  };
  const api = {
    async postJson(url, body) {
      posts.push([url, structuredClone(body)]);
      const custom = onPost ? await onPost(body) : undefined;
      if (custom !== undefined) return custom;
      const key = Object.keys(body)[0];
      const reply = typeof replies[key] === 'function' ? replies[key](body) : replies[key];
      return reply === null ? { ok: false, kind: 'network', status: 0, data: null, error: 'Network request failed.' } : okReply(reply);
    },
    async getJson() { return okReply({ rev: 0, items: [] }); },
  };
  const { st, adapter } = readingSurface(surface);
  const sync = createReadingSync({
    api, control, timers: clock, now: () => clock.now, raf: (fn) => clock.setTimeout(fn, 16), notify: (m) => notes.push(m),
    storage, openFiles, watchFactory: (url) => {
      const source = createFakeEventSource(url);
      sources.push(source);
      return source;
    },
    ...(followIdleMs !== undefined ? { followIdleMs } : {}),
  });
  sync.attachSurface(adapter);
  t.after(() => sync.close());
  const advance = async (ms) => { clock.advance(ms); await drain(); };
  // Legacy wire: every frame is an unnamed `message` event; the payload's kind selects the handler.
  const emit = (_kind, data, id = '1') => sources[0].emit('message', { data: data === null ? 'null' : JSON.stringify(data), lastEventId: id });
  const bodies = (key) => posts.filter(([, body]) => key in body).map(([, body]) => body[key]);
  return { clock, sync, st, posts, bodies, emit, advance, notes, replies, sources };
}

test('reading: open fetches without moving the pointer, restores, and only a gesture-driven scroll saves on the server base', async (t) => {
  const h = readingHarness(t);
  const result = await h.sync.loadDocument('docs/book.pdf', { name: 'book.pdf', id: 'item-1', ver: 'v1', meta: 'm1' });
  assert.deepEqual(h.bodies('open'), [{ rel: 'docs/book.pdf', name: 'book.pdf', no_ptr: true }]);
  assert.deepEqual(h.st.light, [P(4)]);
  assert.equal(result.restored, true);
  assert.equal(h.sync.state.baseRev, 10);
  assert.deepEqual(h.bodies('trace'), ['restore ok docs/book.pdf']);
  // Our own restore scroll is programmatic and carries no gesture: never the reader's choice.
  h.sync.onScroll(h.st.target);
  await h.advance(2000);
  assert.deepEqual(h.bodies('save'), []);
  // Negative control for the 1.5 s gesture window: a late scroll is not the reader's either.
  h.sync.userGesture();
  await h.advance(1600);
  h.sync.onScroll(h.st.target);
  await h.advance(1000);
  assert.deepEqual(h.bodies('save'), []);
  h.st.snap = P(7, 0.25);
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(799);
  assert.equal(h.bodies('save').length, 0, 'saves are debounced 800 ms');
  await h.advance(1);
  assert.deepEqual(h.bodies('save'), [{ rel: 'docs/book.pdf', pos: P(7, 0.25), base: 10, doc: 'D1', ver: 'v1' }]);
  assert.equal(h.sync.state.baseRev, 11);
  assert.equal(h.sync.state.dirty, false);
  // Continuous scrolling still saves at least every 5 s.
  for (let i = 0; i < 12; i++) {
    h.sync.userGesture();
    h.sync.onScroll(h.st.target);
    await h.advance(500);
  }
  assert.equal(h.bodies('save').length, 2);
});

test('reading: no base, no write — a failed open blocks saves and beacons until a base is known', async (t) => {
  const h = readingHarness(t, { open: null });
  await h.sync.loadDocument('a.pdf', { name: 'a.pdf' });
  assert.equal(h.sync.state.baseKnown, false);
  assert.equal(h.sync.state.restored, true);
  assert.equal(h.sync.state.error, 'Network request failed.');
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(1000);
  assert.deepEqual(h.bodies('save'), []);
  let beacons = 0;
  assert.equal(h.sync.beacon(() => { beacons++; return true; }), false);
  assert.equal(beacons, 0);
  // A hidden pane cannot be measured, so its scrolls never count.
  h.replies.open = { pos: null, t: 3, doc: 'D', ver: '', meta: '' };
  await h.sync.loadDocument('a.pdf', { name: 'a.pdf', reload: true });
  h.st.shown = false;
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(1000);
  assert.deepEqual(h.bodies('save'), []);
  // Positive control: visible, restored, based and gesture-driven writes; the beacon carries the base.
  h.st.shown = true;
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(800);
  assert.equal(h.bodies('save').length, 1);
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  let blob = null;
  assert.equal(h.sync.beacon((url, body) => { assert.equal(url, '/api/read'); blob = body; return true; }), true);
  assert.equal(blob.type, 'application/json');
  assert.deepEqual(JSON.parse(await blob.text()), { save: { rel: 'a.pdf', pos: P(2), base: 11, doc: 'D' } });
});

test('reading CAS: a stale reply adopts the winner, follows it only when idle, and never resubmits the loser', async (t) => {
  const pending = Promise.withResolvers();
  const h = readingHarness(t, { followIdleMs: 0, onPost: (body) => (body.save ? pending.promise : undefined) });
  await h.sync.loadDocument('b.pdf', { name: 'b.pdf' });
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(800);
  assert.equal(h.bodies('save').length, 1);
  await h.advance(2000);
  pending.resolve(okReply({ ok: true, stale: true, t: 13, pos: P(9), doc: 'D1' }));
  await h.advance(0);
  await h.advance(0);
  assert.equal(h.sync.state.baseRev, 13);
  assert.deepEqual(h.st.light, [P(4), P(9)]);
  assert.deepEqual(h.sync.state.serverPosition, { t: 13, pos: P(9) });
  assert.equal(h.bodies('save').length, 1, 'the losing position is never resubmitted');

  // Negative control: while the reader is still active, the winner only becomes the base.
  const busy = readingHarness(t, { onPost: (body) => (body.save ? okReply({ ok: true, stale: true, t: 13, pos: P(9) }) : undefined) });
  await busy.sync.loadDocument('b.pdf', { name: 'b.pdf' });
  busy.sync.userGesture();
  busy.sync.onScroll(busy.st.target);
  await busy.advance(800);
  await busy.advance(20000);
  assert.equal(busy.sync.state.baseRev, 13);
  assert.deepEqual(busy.st.light, [P(4)]);
});

test('reading: a changed source marks the open item stale and never advances the base', async (t) => {
  const marks = [];
  const openFiles = { markStale: (id) => marks.push(id), setLoadedMetadata: () => true, applyWatchSnapshot() {}, refresh: async () => true };
  const h = readingHarness(t, {
    openFiles,
    onPost: (body) => (body.save ? okReply({ ok: true, stale: true, version_mismatch: true, t: 20, pos: P(1), ver: 'v2' }) : undefined),
  });
  await h.sync.loadDocument('c.pdf', { name: 'c.pdf', id: 'item-c', ver: 'v1' });
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(800);
  assert.deepEqual(marks, ['item-c']);
  assert.equal(h.sync.state.baseRev, 10);
  assert.equal(h.sync.state.dirty, false);
  // The file changed between reading it and fetching its position: no base, no restore target.
  await h.sync.loadDocument('c.pdf', { name: 'c.pdf', id: 'item-c', ver: 'v0', reload: true });
  assert.deepEqual(marks, ['item-c', 'item-c']);
  assert.equal(h.sync.state.baseKnown, false);
});

test('reading follow: remote positions apply for this document, newer t and same version, after the guard and the 1 s gap', async (t) => {
  const h = readingHarness(t);
  await h.sync.loadDocument('d.pdf', { name: 'd.pdf', ver: 'v1' });
  assert.equal(h.sources[0].url, '/api/read/watch');
  const pos = (n, page, extra = {}) => ({ kind: 'pos', rel: 'd.pdf', t: n, doc: 'D1', pos: P(page), ...extra });
  h.emit('pos', pos(9, 1));
  h.emit('pos', pos(12, 2, { doc: 'OTHER' }));
  h.emit('pos', pos(12, 2, { ver: 'v0' }));
  h.emit('pos', pos(12, 2, { doc: undefined, rel: 'elsewhere.pdf' }));
  await h.advance(5000);
  assert.deepEqual(h.st.light, [P(4)]);
  h.emit('pos', pos(12, 3));
  await h.advance(0);
  assert.deepEqual(h.st.light, [P(4), P(3)]);
  assert.equal(h.sync.state.baseRev, 12);
  h.sync.userGesture();
  h.emit('pos', pos(14, 5));
  await h.advance(10000);
  assert.deepEqual(h.st.light.length, 2, 'never moves an active reader');
  await h.advance(60);
  assert.deepEqual(h.st.light.at(-1), P(5));
  h.emit('pos', pos(15, 6));
  h.emit('pos', pos(16, 7));
  await h.advance(989);
  assert.equal(h.st.light.length, 3);
  await h.advance(1);
  assert.deepEqual(h.st.light.slice(3), [P(7)], 'bursts coalesce to the newest, at most one per second');
  h.emit('pos', pos(16, 8));
  await h.advance(5000);
  assert.equal(h.st.light.length, 4, 'an echo of an already seen t is ignored');
});

test('reading: a user scroll after a remote update supersedes the pending follow and saves on the newer base', async (t) => {
  const h = readingHarness(t);
  await h.sync.loadDocument('e.pdf', { name: 'e.pdf', ver: 'v1' });
  h.sync.userGesture();
  h.emit('pos', { kind: 'pos', rel: 'e.pdf', t: 30, doc: 'D1', pos: P(8) });
  assert.equal(h.sync.state.followPending, true);
  h.sync.onScroll(h.st.target);
  assert.equal(h.sync.state.followPending, false);
  assert.equal(h.sync.state.baseRev, 30);
  await h.advance(800);
  assert.equal(h.bodies('save').at(-1).base, 30);
  await h.advance(20000);
  assert.deepEqual(h.st.light, [P(4)], 'the superseded remote position is never applied');
});

test('reading restore: waits for content, holds the view, retries every 5 s up to 12 times, then reports and opens the gate', async (t) => {
  const mdPos = { v: 1, view: 'md', tp: { on: false, mode: 'zh' }, at: { sig: 'Chapter one', rel: 0.2 } };
  const h = readingHarness(t, { surface: { view: 'md', loaded: false, lightOk: false }, open: { pos: mdPos, t: 5, doc: 'D', ver: '', meta: '' } });
  const loading = h.sync.loadDocument('f.md', { name: 'f.md' });
  await h.advance(0);
  assert.deepEqual(h.st.holds, [true]);
  await h.advance(1000);
  assert.equal(h.st.light.length, 0, 'no placement before the content exists');
  h.st.loaded = true;
  await h.advance(200);
  await loading;
  assert.equal(h.st.light.length, 1);
  assert.equal(h.sync.state.restored, false);
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  await h.advance(1000);
  assert.deepEqual(h.bodies('save'), [], 'an unrestored view never saves');
  for (let i = 0; i < 12; i++) await h.advance(5000);
  assert.equal(h.st.light.length, 13);
  assert.deepEqual(h.notes, ['未能恢复上次的阅读位置']);
  assert.equal(h.sync.state.restored, true);
  assert.equal(h.st.holds.at(-1), false);
  assert.equal(h.bodies('trace').at(-1), 'restore fail f.md');

  const k = readingHarness(t, { surface: { view: 'md', lightOk: false }, open: { pos: mdPos, t: 5, doc: 'D', ver: '', meta: '' } });
  await k.sync.loadDocument('f.md', { name: 'f.md' });
  k.sync.takeOver();
  assert.equal(k.sync.state.restored, true);
  assert.equal(k.st.holds.at(-1), false);
  await k.advance(60000);
  assert.equal(k.st.light.length, 1, '"Start from here" stops the retries');
});

test('reading restore is deferred while the pane is hidden and placed when it is revealed', async (t) => {
  const h = readingHarness(t, { surface: { shown: false } });
  await h.sync.loadDocument('g.pdf', { name: 'g.pdf' });
  assert.deepEqual(h.st.light, []);
  assert.equal(h.sync.state.restored, false);
  h.sync.reveal();
  assert.deepEqual(h.st.light, []);
  h.st.shown = true;
  h.sync.reveal();
  await h.advance(0);
  assert.deepEqual(h.st.light, [P(4)]);
  assert.equal(h.sync.state.restored, true);
});

test('reading watch: open_list feeds the list, resync refetches and peeks, and only a reconnect resyncs', async (t) => {
  const lists = [];
  let refreshes = 0;
  const openFiles = {
    applyWatchSnapshot: (d) => lists.push(d.rev), refresh: async () => { refreshes++; return true; },
    setLoadedMetadata: () => true, markStale() {},
  };
  const h = readingHarness(t, { openFiles });
  await h.sync.loadDocument('h.pdf', { name: 'h.pdf' });
  h.sources[0].emit('open', {});
  await h.advance(0);
  assert.equal(refreshes, 0, 'the first open is not a resync');
  h.emit('open_list', { kind: 'open_list', action: 'open', id: 'x', rev: 3, items: [], last_active_id: null });
  assert.deepEqual(lists, [3]);
  assert.equal(h.sync.state.openList.rev, 3);
  const peeks = h.bodies('peek').length;
  h.emit('resync', { kind: 'resync', seq: 9 }, '9');
  await h.advance(0);
  assert.equal(refreshes, 1);
  assert.deepEqual(h.bodies('peek').slice(peeks), [{ rel: 'h.pdf' }]);
  h.sources[0].emit('error', {});
  h.sources[0].emit('open', {});
  await h.advance(0);
  assert.equal(refreshes, 2);
  h.sync.close();
  assert.equal(h.sources[0].closed, true);
});

test('reading switch and close: begin flushes the previous document first; close clears the pointer only when asked', async (t) => {
  const h = readingHarness(t);
  await h.sync.loadDocument('/srv/docs/i.pdf', { name: 'i.pdf' });
  assert.equal(h.bodies('open')[0].rel, 'abs:/srv/docs/i.pdf');
  h.sync.userGesture();
  h.sync.onScroll(h.st.target);
  assert.equal(await h.sync.beginDocument('j.pdf', 'j.pdf'), true);
  assert.deepEqual(h.bodies('save').map((s) => [s.rel, s.base]), [['abs:/srv/docs/i.pdf', 10]]);
  assert.equal(h.sync.state.rel, 'j.pdf');
  assert.equal(h.sync.state.baseKnown, false);
  const slow = h.sync.beginDocument('k.pdf');
  const fast = h.sync.beginDocument('l.pdf');
  assert.equal(await slow, false);
  assert.equal(await fast, true);
  await h.sync.loadDocument('l.pdf', { name: 'l.pdf' });
  h.sync.closeDocument(true);
  await h.advance(0);
  const closes = () => h.posts.filter(([, body]) => 'close' in body).map(([, body]) => body);
  assert.deepEqual(closes(), []);
  await h.sync.loadDocument('l.pdf', { name: 'l.pdf' });
  h.sync.closeDocument(false);
  await h.advance(0);
  assert.deepEqual(closes(), [{ close: true, if_rel: 'l.pdf' }]);
  assert.equal(h.sync.state.rel, null);
  assert.equal(readRel('/a'), 'abs:/a');
  assert.equal(readRel('a'), 'a');
});

test('reading return: syncNewer follows a newer position immediately; follow off adopts the base silently', async (t) => {
  const storage = createFakeStorage();
  const h = readingHarness(t, { storage });
  await h.sync.loadDocument('m.pdf', { name: 'm.pdf' });
  h.replies.peek = { pos: P(20), t: 40, doc: 'D1', ver: 'v1', meta: 'm1' };
  await h.sync.syncNewer(false, true);
  await h.advance(0);
  assert.deepEqual(h.st.light.at(-1), P(20));
  h.sync.setFollowEnabled(false);
  assert.equal(storage.getItem('ws_pv_follow'), '0');
  h.emit('pos', { kind: 'pos', rel: 'm.pdf', t: 50, doc: 'D1', pos: P(30) });
  await h.advance(20000);
  assert.deepEqual(h.st.light.at(-1), P(20));
  assert.equal(h.sync.state.baseRev, 50);
  assert.equal(createReadingSync({ api: { postJson() {} }, watch: false, storage }).followEnabled, false);
});

/* ── geometry: content-anchored measure and placement per view ────────────────────────── */

function geometryFixture({ kind = 'text', mode = 'source', frame = null, pdfView = null } = {}) {
  const doc = createFakeDocument();
  const sourcePre = doc.createElement('pre');
  const renderedPane = doc.createElement('div');
  const previewFrame = doc.createElement('iframe');
  const view = { activeDocument: kind ? { kind } : null, previewMode: mode, pdfView, elements: { sourcePre, renderedPane, previewFrame } };
  let shown = true;
  const geometry = createReadingGeometry({ document: doc, view, frame, isPaneVisible: () => shown });
  return { doc, view, sourcePre, renderedPane, previewFrame, geometry, hide() { shown = false; }, show() { shown = true; } };
}

test('geometry Markdown: measures the block under the 35% line and places by loose content key', () => {
  const g = geometryFixture({ kind: 'text', mode: 'rendered' });
  const pane = g.renderedPane;
  pane.clientHeight = 400;
  pane.scrollHeight = 2000;
  const md = g.doc.createElement('div');
  md.className = 'mdview pv-mdview';
  const texts = ['Alpha intro text here', '', 'Beta section body words', 'Gamma **closing** remarks, at length'];
  texts.forEach((text, i) => {
    const block = g.doc.createElement(text ? 'p' : 'hr');
    block.textContent = text;
    block.getBoundingClientRect = () => {
      const top = i * 200 - pane.scrollTop;
      return { top, bottom: top + 200, height: 200, left: 0, right: 600, width: 600 };
    };
    md.appendChild(block);
  });
  pane.appendChild(md);
  assert.equal(g.geometry.kind(), 'md');
  assert.deepEqual(g.geometry.snapshot(), { v: 1, view: 'md', tp: { on: false, mode: 'zh' }, at: { sig: 'Alpha intro text here', rel: 0.7 } });
  pane.scrollTop = 250;
  assert.deepEqual(g.geometry.snapshot().at, { sig: 'Beta section body words', rel: 0 }, 'empty blocks are skipped');
  return g.geometry.applyLight({ view: 'md', at: { sig: 'GAMMA closing remarks!', rel: 0.5 } }).then((ok) => {
    assert.equal(ok, true);
    assert.equal(pane.scrollTop, 250 + (600 - 250 + 100) - 140);
    g.hide();
    assert.equal(g.geometry.snapshot(), null, 'a hidden pane is never measured');
    g.show();
    assert.equal(looseKey('Gamma **closing**, Remarks'), 'gammaclosingremarks');
  });
});

test('geometry text: binary-searches the character at the anchor and restores by signature, offset or loose key', async () => {
  const g = geometryFixture({ kind: 'text', mode: 'source' });
  const pre = g.sourcePre;
  pre.clientHeight = 400;
  pre.scrollHeight = 800;
  const text = Array.from({ length: 40 }, (_, i) => `L${String(i).padStart(2, '0')}-words.`).join('');
  pre.appendChild(g.doc.createTextNode(text));
  g.doc.createRange = () => {
    let start = 0;
    let end = 0;
    return {
      setStart(_node, i) { start = i; },
      setEnd(_node, j) { end = j; },
      getBoundingClientRect() {
        const top = Math.floor(start / 10) * 20 - pre.scrollTop;
        return { top, bottom: top + 20, height: 20, width: (end - start) * 8, left: 0, right: 0 };
      },
    };
  };
  assert.equal(g.geometry.kind(), 'text');
  assert.deepEqual(g.geometry.snapshot().at, { sig: text.slice(70, 110), off: 70, len: 400 });
  assert.equal(await g.geometry.applyLight({ view: 'text', at: { sig: 'L20-words.L21', off: 0, len: 400 } }), true);
  assert.equal(pre.scrollTop, 400 - 140);
  pre.scrollTop = 0;
  assert.equal(await g.geometry.applyLight({ view: 'text', at: { sig: 'not in this file', off: 120, len: 999 } }), false,
    'a changed file never trusts the stored offset');
  assert.equal(await g.geometry.applyLight({ view: 'text', at: { sig: 'not in this file', off: 120, len: 400 } }), true);
  assert.equal(pre.scrollTop, 240 - 140);
  pre.scrollTop = 0;
  assert.equal(await g.geometry.applyCross({ view: 'md', at: { sig: 'l25 WORDS l26' } }), true, 'cross-view by loose key');
  assert.equal(pre.scrollTop, 500 - 140);
  assert.equal(await g.geometry.applyCross({ view: 'md', at: { sig: 'tiny' } }), false);
});

test('geometry PDF, isolated frame and image views delegate to their own anchors', async () => {
  const placed = [];
  const pages = [1, 2, 3];
  const pdfView = {
    numPages: 3, container: { querySelectorAll: () => pages },
    pageAtAnchor: () => ({ page: 3, rel: 0.25 }), scrollToAnchor: (at) => { placed.push(at); return true; },
  };
  const g = geometryFixture({ kind: 'pdf', mode: 'rendered', pdfView });
  g.renderedPane.clientHeight = 400;
  assert.deepEqual(g.geometry.snapshot(), { v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 3, rel: 0.25 } });
  pages.pop();
  assert.equal(g.geometry.snapshot(), null, 'a PDF with unbuilt pages is not loaded');
  pages.push(3);
  assert.equal(await g.geometry.applyLight(P(2)), true);
  assert.equal(await g.geometry.applyLight({ ...P(2), view: 'md' }), false, 'light placement needs the same view');
  assert.equal(await g.geometry.applyCross({ view: 'tp', at: { page: 5, prel: 0.4, rel: 0.9 } }), true);
  assert.deepEqual(placed, [{ page: 2, rel: 0.5 }, { page: 5, rel: 0.4 }]);

  const gotos = [];
  const frame = { ready: false, position: { b: 4, rel: 0.1, sig: 'Heading' }, goto: async (a) => { gotos.push(a); return true; } };
  const f = geometryFixture({ kind: 'frame', mode: 'frame', frame });
  assert.equal(f.geometry.kind(), 'none', 'a frame without the helper ready is not measurable');
  frame.ready = true;
  assert.equal(f.geometry.kind(), 'orig');
  assert.deepEqual(f.geometry.snapshot().at, { b: 4, rel: 0.1, sig: 'Heading' });
  await f.geometry.applyLight({ view: 'orig', at: { b: 4, rel: 0.1, sig: 'Heading' } });
  await f.geometry.applyLight({ view: 'orig', at: { b: 4, rel: 0.1, sig: 'Heading' } }, () => true, true);
  await f.geometry.applyCross({ view: 'md', at: { sig: 'Heading text', rel: 0.3 } });
  assert.deepEqual(gotos, [{ b: 4, rel: 0.1 }, { sig: 'Heading', rel: 0.1 }, { sig: 'Heading text', rel: 0.3 }]);

  const i = geometryFixture({ kind: 'image', mode: 'rendered' });
  const img = i.doc.createElement('img');
  i.renderedPane.appendChild(img);
  i.renderedPane.scrollHeight = 1400;
  assert.equal(i.geometry.snapshot(), null);
  Object.assign(img, { complete: true, naturalWidth: 10 });
  i.renderedPane.scrollTop = 500;
  assert.deepEqual(i.geometry.snapshot().at, { frac: 0.5 });
  assert.equal(await i.geometry.applyLight({ view: 'img', at: { frac: 0.25 } }), true);
  assert.equal(i.renderedPane.scrollTop, 250);
});

/* ── open-files strip (legacy pv*) ─────────────────────────────────────────────────────── */

function translationFixture(doc, { srcKind = 'pdf', mode = 'zh' } = {}) {
  const flow = doc.createElement('div');
  flow.clientHeight = 200;
  flow.scrollHeight = 1000;
  const second = (srcKind === 'pdf' ? '001\n' : '') + 'A distinctive paragraph in the source document';
  const units = ['First section of the document', second].map((text, i) => {
    const el = doc.createElement('section');
    Object.assign(el, { offsetTop: 400 * i, offsetHeight: 400 });
    return { kind: 'page', page: i + 1, text, el };
  });
  return {
    flow, mode, on: mode !== 'src', active: mode !== 'src', units,
    hasUnits: () => units.some((u) => u.el),
    captureAnchor: () => readFlowMark(units, flow, srcKind),
    async applyState({ on, mode: next, mark }, { stillValid }) {
      if (!stillValid()) return { back: false };
      this.on = on;
      this.active = on;
      this.mode = next;
      return { back: applyMarkToFlow(units, flow, mark) };
    },
    applyMark: (mark, { stillValid }) => stillValid() && applyMarkToFlow(units, flow, mark),
    placePage: (page) => placeFlow(units, flow, page),
    placeSig: (at) => placeFlowSig(units, flow, at),
  };
}

test('reading translation: a late-bound flow restores the exact mark, saves its own gesture scroll, and follows both ways without switching', async (t) => {
  const original = [];
  const pdfView = {
    numPages: 2, container: { querySelectorAll: () => [1, 2] },
    pageAtAnchor: () => ({ page: 1, rel: 0 }),
    scrollToAnchor: (at) => { original.push(at); return true; },
  };
  const source = geometryFixture({ kind: 'pdf', mode: 'rendered', pdfView });
  const translated = geometryFixture({ kind: 'pdf', mode: 'rendered', pdfView });
  const tr = translationFixture(translated.doc, { mode: 'src' });
  const mark = { sig: 'A distinctive paragraph in the source do', rel: 0.25, mode: 'zh', page: 2, prel: 0.25 };
  const pos = { v: 1, view: 'tp', tp: { on: true, mode: 'zh', mark }, at: mark };
  const h = readingHarness(t, { open: { t: 10, pos, doc: 'D1', ver: 'v1' } });
  const s = readingHarness(t, { open: { t: 10, pos: null, doc: 'D1', ver: 'v1' } });
  h.sync.attachSurface(translated.geometry);
  s.sync.attachSurface(source.geometry);
  assert.equal(translated.geometry.kind(), 'pdf');
  translated.view.translateController = tr;
  const applied = [];
  let settleValid;
  const applyState = tr.applyState.bind(tr);
  tr.applyState = (state, opts) => {
    applied.push(state);
    settleValid = opts.stillValid;
    return applyState(state, opts);
  };
  assert.equal((await h.sync.loadDocument('docs/book.pdf')).restored, true);
  await s.sync.loadDocument('docs/book.pdf');
  assert.deepEqual(applied, [pos.tp]);
  assert.equal(tr.flow.scrollTop, 430);
  assert.equal(settleValid(), true, 'the exact mark can settle as the translated layout grows');
  assert.equal(translated.geometry.kind(), 'tp');
  assert.equal(translated.geometry.box(), tr.flow);
  assert.equal(translated.geometry.isScrollTarget(translated.renderedPane), false);
  assert.deepEqual(h.sync.snapshot(), pos);
  translated.hide();
  assert.equal(translated.geometry.snapshot(), null);
  translated.show();

  h.emit('message', { rel: 'docs/book.pdf', doc: 'D1', ver: 'v1', t: 12, pos: P(2, 0.5) });
  await h.advance(1);
  assert.equal(tr.flow.scrollTop, 530);
  assert.equal(tr.mode, 'zh');
  assert.equal(translated.geometry.kind(), 'tp');
  assert.equal(h.sync.state.baseRev, 12);
  assert.equal(applied.length, 1, 'passive follow never applies translation state');
  assert.equal(settleValid(), false, 'a previous exact mark cannot settle over newer follow placement');
  const followed = h.sync.snapshot();
  s.emit('message', { rel: 'docs/book.pdf', doc: 'D1', ver: 'v1', t: 12, pos: followed });
  await s.advance(1);
  assert.deepEqual(original, [{ page: 2, rel: 0.5 }]);
  assert.equal(source.geometry.kind(), 'pdf');
  assert.equal(s.sync.state.baseRev, 12);

  h.replies.save = { t: 13 };
  h.sync.userGesture();
  h.sync.onScroll(translated.renderedPane);
  assert.equal(h.sync.state.dirty, false);
  tr.flow.scrollTop = 630;
  h.sync.onScroll(tr.flow);
  assert.equal(h.sync.state.dirty, true);
  await h.advance(800);
  assert.deepEqual(h.bodies('save').map(({ base, pos: saved }) => ({ base, pos: saved })), [{
    base: 12, pos: { ...pos, tp: { ...pos.tp, mark: { ...mark, rel: 0.75, prel: 0.75 } }, at: { ...mark, rel: 0.75, prel: 0.75 } },
  }]);
});

test('reading translation: reload reactivates the committed translator and keeps source and stream signature follow passive', async (t) => {
  const g = geometryFixture({ kind: 'text', mode: 'rendered' });
  const md = g.doc.createElement('div');
  md.className = 'mdview';
  const source = g.doc.createElement('p');
  source.textContent = 'A distinctive paragraph in the **source** document';
  source.getBoundingClientRect = () => ({ top: 400 - g.renderedPane.scrollTop, height: 400 });
  md.appendChild(source);
  g.renderedPane.appendChild(md);
  const tr = translationFixture(g.doc, { srcKind: 'text', mode: 'src' });
  g.view.translateController = tr;
  const h = readingHarness(t, { open: { t: 10, pos: null } });
  h.sync.attachSurface(g.geometry);
  await h.sync.loadDocument('notes.md');
  const mark = { sig: 'A distinctive paragraph in the source do', rel: 0.25, mode: 'zh' };
  const pos = { v: 1, view: 'tp', tp: { on: true, mode: 'zh', mark }, at: mark };
  assert.equal((await h.sync.loadDocument('notes.md', { reload: true, pos })).placed, true);
  assert.equal(tr.flow.scrollTop, 430);
  assert.equal(await g.geometry.applyCross({ view: 'md', at: { sig: source.textContent, rel: 0.5 } }), true);
  assert.equal(tr.flow.scrollTop, 530);
  assert.equal(tr.mode, 'zh');
  tr.mode = 'src';
  const at = { ...mark, rel: 0.5 };
  assert.equal(await g.geometry.applyCross({ ...pos, at }), true);
  assert.equal(g.renderedPane.scrollTop, 460);
  assert.equal(tr.mode, 'src');
  assert.equal(await g.geometry.applyCross({ ...pos, at: { ...at, sig: 'No matching source paragraph' } }), false);
  assert.equal(g.renderedPane.scrollTop, 460);
});

test('reading translation: a superseded forward restore cannot place its old anchor', async (t) => {
  const g = geometryFixture({ kind: 'text', mode: 'source' });
  g.sourcePre.appendChild(g.doc.createTextNode('First section of the document'));
  const tr = translationFixture(g.doc, { srcKind: 'text', mode: 'src' });
  g.view.translateController = tr;
  const mark = { sig: 'A distinctive paragraph in the source do', rel: 0.25, mode: 'zh' };
  const pos = { v: 1, view: 'tp', tp: { on: true, mode: 'zh', mark }, at: mark };
  const h = readingHarness(t, { open: { t: 10, pos } });
  h.sync.attachSurface(g.geometry);
  let finish;
  const applyState = tr.applyState.bind(tr);
  tr.applyState = (state, opts) => new Promise((resolve) => {
    finish = () => resolve(applyState(state, opts));
  });
  const first = h.sync.loadDocument('old.txt');
  await drain();
  assert.equal(typeof finish, 'function');
  await h.sync.beginDocument('new.txt');
  finish();
  assert.deepEqual(await first, { ok: false, reason: 'superseded' });
  assert.equal(tr.flow.scrollTop, 0);
  assert.equal(tr.on, false);
});

test('open files: this window picks the current file, labels disambiguate, remote closes stay listed, wire bodies match legacy', async () => {
  const commands = [];
  const postReplies = [];
  let getReply = null;
  const opIds = ['op-1', 'op-2'];
  const api = {
    postJson: async (url, body) => { commands.push([url, body]); return okReply(postReplies.shift()); },
    getJson: async (url, opts) => { commands.push([url, opts]); return okReply(getReply); },
  };
  const files = createOpenFilesController({ api, newOpId: () => opIds.shift() });
  const a = { id: 'a', rel: 'docs/x/readme.md', name: 'readme.md', rev: 2 };
  const b = { id: 'b', rel: 'docs/y/readme.md', name: 'readme.md', rev: 1 };
  const c = { id: 'c', rel: 'abs:/srv/notes.txt', name: 'notes.txt', rev: 1 };
  const d = { id: 'd', rel: 'other/x/readme.md', name: 'readme.md', rev: 1 };
  assert.equal(files.applyWatchSnapshot({ rev: 5, items: [a, b, c, d], last_active_id: 'b' }), true);
  const labels = Object.fromEntries(files.state.items.map((item) => [item.id, item.label]));
  assert.deepEqual(labels, { a: 'docs/x/readme.md', b: 'y/readme.md', c: 'notes.txt', d: 'other/x/readme.md' });
  assert.equal(files.state.items.find((item) => item.id === 'c').fullPath, '/srv/notes.txt');
  assert.equal(pvPath('abs:/srv/notes.txt'), '/srv/notes.txt');
  assert.equal(files.state.items.some((item) => item.active), false, 'the shared last_active_id never picks this window file');
  assert.equal(files.state.lastActiveId, 'b');
  assert.equal(files.menu.getTriggerState().active, false);
  files.setCurrent(a);
  assert.equal(files.state.items.find((item) => item.active).id, 'a');
  assert.equal(files.applyWatchSnapshot({ rev: 5, items: [a, b, c, d], last_active_id: 'b' }), true, 'equal revisions are idempotent');
  assert.equal(files.applyWatchSnapshot({ rev: 4, items: [] }), false);
  for (const bad of [{ rev: 6, items: [a, a] }, { rev: 6, items: [{ ...a, rel: '' }] }, { rev: 6.5, items: [] }, { rev: 6 }, null]) {
    assert.equal(files.applyWatchSnapshot(bad), false);
  }
  assert.equal(files.state.rev, 5);
  assert.equal(files.applyWatchSnapshot({ rev: 6, items: [b, c], last_active_id: 'b' }), true);
  const row = files.state.items.find((item) => item.id === 'a');
  assert.deepEqual([row.tag, row.remoteClosed, row.active], ['另一端已关闭', true, true]);
  assert.equal(files.applyWatchSnapshot({ rev: 7, items: [a, b, c], last_active_id: 'a' }), true);
  assert.equal(files.state.items.find((item) => item.id === 'a').tag, '');

  postReplies.push({ ok: true, rev: 8, items: [a, b, c], last_active_id: 'a', item: a });
  const opened = await files.open('docs/x/readme.md', { name: 'readme.md' });
  assert.deepEqual(commands.at(-1), ['/api/preview/open', { action: 'open', rel: 'docs/x/readme.md', name: 'readme.md', abs: false, op_id: 'op-1' }]);
  assert.equal(opened.item.id, 'a');
  postReplies.push({ ok: false, stale: true });
  getReply = { rev: 9, items: [a, b, c], last_active_id: 'a' };
  const stale = await files.close('b');
  assert.deepEqual(commands.at(-2), ['/api/preview/open', { action: 'close', id: 'b', if_rev: 1, op_id: 'op-2' }]);
  assert.deepEqual(commands.at(-1), ['/api/preview/open', { cache: 'no-store' }], 'a refused close refetches the list');
  assert.equal(stale.reason, 'stale');
  assert.equal(files.state.rev, 9);
  assert.equal((await files.close('missing')).reason, 'missing_item_revision');
});

test('open files: disk staleness uses 64-item probes, loaded baselines, missing/cloud tags, and never clears on an incomplete probe', async () => {
  const files = createOpenFilesController();
  const items = Array.from({ length: 129 }, (_, i) => ({ id: `i${i}`, rel: `docs/${i}.txt`, name: `${i}.txt`, rev: 1 }));
  files.applyWatchSnapshot({ rev: 1, items, last_active_id: null });
  files.setLoadedMetadata('i0', { ver: 'v1', meta: 'm1' });
  files.setLoadedMetadata('i64', { ver: 'v1', meta: 'm1' });
  const batches = [];
  await files.checkUpdates((batch) => {
    batches.push(batch.length);
    return { states: Object.fromEntries(batch.map(({ id }) => [id, id === 'i64'
      ? { status: 'missing', ver: null, meta: null } : { status: 'ok', ver: 'v1', meta: id === 'i0' ? 'm2' : 'm1' }])) };
  });
  assert.deepEqual(batches, [64, 64, 1]);
  assert.deepEqual(files.state.staleIds, new Set(['i0']));
  assert.equal(files.state.items.find((item) => item.id === 'i64').tag, '文件已移走');
  await files.checkUpdates(() => ({ states: { i0: { status: 'dataless', ver: 'v1' } } }));
  assert.ok(files.state.staleIds.has('i0'), 'an incomplete probe never clears staleness');
  assert.equal(files.state.items[0].tag, '云端文件');
  await files.checkUpdates(() => ({ states: { i0: { status: 'ok', ver: 'v1', meta: 'm1' } } }));
  assert.equal(files.state.staleIds.has('i0'), false);
  assert.equal(files.markStale('i1'), true);
  assert.ok(files.state.staleIds.has('i1'));
  files.setLoadedMetadata('i1', { ver: 'v2' });
  assert.equal(files.state.staleIds.has('i1'), false, 'a reload clears forced staleness');
  const gate = Promise.withResolvers();
  const probing = files.checkUpdates(() => gate.promise);
  files.applyWatchSnapshot({ rev: 2, items, last_active_id: null });
  gate.resolve({ states: { i0: { status: 'ok', ver: 'v9', meta: 'm9' } } });
  assert.equal((await probing).reason, 'superseded');
  assert.equal(files.state.staleIds.has('i0'), false);
});

/* ── popout fakes ─────────────────────────────────────────────────────── */

const settle = async (rounds = 6) => { for (let i = 0; i < rounds; i++) await tick(); };

// BroadcastChannel bus: delivery is asynchronous (microtask) and never echoes to the sender.
function createBus() {
  const members = new Set();
  function factory(name) {
    const listeners = new Set();
    const channel = {
      name,
      closed: false,
      listeners,
      addEventListener(type, fn) { if (type === 'message') listeners.add(fn); },
      removeEventListener(type, fn) { if (type === 'message') listeners.delete(fn); },
      postMessage(data) {
        if (channel.closed) throw new Error('InvalidStateError');
        const copy = structuredClone(data);
        for (const peer of members) {
          if (peer === channel) continue;
          queueMicrotask(() => {
            if (peer.closed) return;
            for (const fn of [...peer.listeners]) fn({ data: structuredClone(copy) });
          });
        }
      },
      close() { channel.closed = true; members.delete(channel); },
    };
    members.add(channel);
    return channel;
  }
  function peer() {
    const seen = [];
    const channel = factory(POPOUT_CHANNEL);
    channel.addEventListener('message', (event) => seen.push(event.data));
    return { channel, seen, send: (m) => channel.postMessage(m) };
  }
  return { factory, peer, members };
}

function popWindow({ search = '', storage }) {
  const win = createFakeWindow();
  win.localStorage = storage;
  const setUrl = (href) => {
    const url = new URL(href, win.location.origin);
    win.location.pathname = url.pathname;
    win.location.search = url.search;
    win.location.href = url.href;
  };
  setUrl(`/${search}`);
  win.screenX = 10;
  win.screenY = 20;
  win.history = { calls: [], replaceState(_state, _title, url) { this.calls.push(url); setUrl(url); } };
  win.opened = [];
  win.blockPopups = false;
  win.open = (url, target, features) => {
    if (win.blockPopups) return null;
    const child = {
      url, target, features, closed: false, replaced: null, focused: 0,
      location: { replace(href) { child.replaced = href; } },
      focus() { child.focused++; },
      close() { child.closed = true; },
    };
    win.opened.push(child);
    return child;
  };
  win.closeCalls = 0;
  win.close = () => { win.closeCalls++; };
  return win;
}

const PDF_POS = Object.freeze({ v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 4, rel: 0.5 } });

function fakeReading(initial = null) {
  const calls = [];
  let current = initial;
  let active = null;
  return {
    calls,
    setCurrent(value) { current = value; },
    setActive(value) { active = value; },
    hooks: {
      current: () => current,
      snapshot: () => (current ? structuredClone(PDF_POS) : null),
      flush: async () => { calls.push(['flush']); },
      open: async (rel, name, opts) => { calls.push(['open', rel, name, opts]); current = { rel, name }; },
      close: (keep) => { calls.push(['close', keep]); current = null; },
      restoreLast: async () => { calls.push(['restoreLast']); },
      activeItem: () => active,
    },
  };
}

function harness(t) {
  const clock = createFakeTimers().install();
  const disposers = [];
  const bus = createBus();
  t.after(() => {
    for (const dispose of disposers) dispose();
    clock.uninstall();
  });
  function make({ search = '', current = null, storage = createFakeStorage(), channel = true, dirValue } = {}) {
    const win = popWindow({ search, storage });
    const reading = fakeReading(current);
    const stubHost = win.document.createElement('div');
    const poppedLog = [];
    const toasts = [];
    const dirCalls = [];
    const dir = dirValue === undefined ? null : { get: () => dirValue, set: (value) => dirCalls.push(value) };
    const popout = createPreviewPopout({
      window: win, document: win.document, storage, sessionStorage: win.sessionStorage,
      channelFactory: channel ? bus.factory : () => { throw new Error('BroadcastChannel unavailable'); },
      timers: clock, now: () => clock.now, reading: reading.hooks, dir, stubHost,
      onPoppedChange: (value) => poppedLog.push(value), notify: (message) => toasts.push(message),
    });
    disposers.push(() => popout.dispose());
    return { win, reading, stubHost, poppedLog, toasts, dirCalls, popout, storage };
  }
  return { clock, bus, make };
}

const stubOf = (host) => findAll(host, (n) => n.getAttribute?.('data-role') === 'popout-stub')[0] ?? null;
const stubButton = (host) => findAll(stubOf(host), (n) => n.tagName === 'BUTTON')[0];

/* ── popout tests ─────────────────────────────────────────────────────── */

test('popout: isPopoutWindow reads ?pop and popBackPos maps only side-by-side positions', () => {
  assert.equal(isPopoutWindow({ search: '?pop=1&host=h' }), true);
  assert.equal(isPopoutWindow({ search: '?win=svc' }), false);
  assert.equal(isPopoutWindow(undefined), false);
  const storage = createFakeStorage();
  const mark = { page: 3, rel: 0.75, prel: 0.25, sig: 'x', mode: 'zh' };
  const both = { v: 1, view: 'tp', tp: { on: true, mode: 'both', mark }, at: mark };
  const plain = { v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 1, rel: 0 } };
  assert.equal(popBackPos(plain, 'a.pdf', storage), plain);
  assert.equal(popBackPos(null, 'a.pdf', storage), null);
  assert.deepEqual(popBackPos(both, 'a.pdf', storage).tp, { on: true, mode: 'zh', mark });
  storage.setItem('pop:pre', JSON.stringify({ rel: 'a.pdf', view: 'tp', tp: { on: true, mode: 'src' } }));
  assert.deepEqual(popBackPos(both, 'a.pdf', storage).tp, { on: true, mode: 'src', mark });
  assert.deepEqual(popBackPos(both, 'other.pdf', storage).tp, { on: true, mode: 'zh', mark });
  storage.setItem('pop:pre', JSON.stringify({ rel: 'a.pdf', view: 'pdf', tp: { on: false, mode: 'zh' } }));
  assert.deepEqual(popBackPos(both, 'a.pdf', storage),
    { v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 3, rel: 0.25 } });
  assert.equal(popBackPos({ ...both, at: { sig: 'no page' } }, 'a.pdf', storage).at, null);
  storage.setItem('pop:pre', '{broken');
  assert.deepEqual(popBackPos(both, 'a.pdf', storage).tp, { on: true, mode: 'zh', mark });
  // When an explicit per-device previewMode is set, popBackPos preserves pos for previewMode resolution.
  storage.setItem('pop:pre', JSON.stringify({ rel: 'a.pdf', view: 'pdf', tp: { on: false, mode: 'zh' } }));
  storage.setItem('ws:preview-mode', 'zh');
  assert.equal(popBackPos(both, 'a.pdf', storage), both);
  storage.setItem('ws:preview-mode', 'both');
  assert.equal(popBackPos(both, 'a.pdf', storage), both);
  storage.setItem('ws:preview-mode', 'src');
  assert.equal(popBackPos(both, 'a.pdf', storage), both);
});

test('geometry restoreTranslate respects per-device previewMode without auto-translating fresh docs or dropping tp.on', async () => {
  const placedPdf = [];
  const placedTpPages = [];
  const applyCalls = [];
  let pref = 'src';
  let bothAllowed = true;
  const pdfView = {
    numPages: 6,
    container: { querySelectorAll: () => [1, 2, 3, 4, 5, 6] },
    pageAtAnchor: () => ({ page: 5, rel: 0.4 }),
    scrollToAnchor: (at) => { placedPdf.push(at); return true; },
  };
  const g = geometryFixture({ kind: 'pdf', mode: 'rendered', pdfView });
  g.renderedPane.clientHeight = 400;
  const flow = g.doc.createElement('div');
  flow.clientHeight = 400;
  let trOn = false;
  let trMode = 'zh';
  g.view.resolveTranslateMode = (stored) => (pref === 'auto' ? stored : (pref === 'both' && !bothAllowed ? 'zh' : pref));
  g.view.translateController = {
    get on() { return trOn; },
    get active() { return trOn; },
    get mode() { return trMode; },
    flow,
    hasUnits: () => trOn,
    captureAnchor: () => ({ page: 5, rel: 0.4, prel: 0.4, sig: 'p5' }),
    placePage: (p) => { placedTpPages.push(p); return true; },
    placeSig: () => false,
    async applyState(st) {
      applyCalls.push(st);
      trOn = Boolean(st.on);
      trMode = st.mode || 'zh';
      return { back: Boolean(st.mark) };
    },
  };

  // 1. Fresh untranslated doc: even when previewMode is zh/both, never auto-translates.
  pref = 'both';
  assert.equal(await g.geometry.restoreTranslate({ v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 2, rel: 0.1 } }, () => true), null);
  assert.equal(applyCalls.length, 0);
  assert.equal(trOn, false);

  // 2. Per-device src restoring a synced translated PDF: skips booting translation, delegates to original PDF, preserves tp.on in snapshot.
  pref = 'src';
  const syncedBoth = { v: 1, view: 'tp', tp: { on: true, mode: 'both', mark: { page: 4, prel: 0.2, sig: 's' } }, at: { page: 4, prel: 0.2, sig: 's' } };
  assert.equal(await g.geometry.restoreTranslate(syncedBoth, () => true), null);
  assert.equal(applyCalls.length, 0, 'src preference must not boot translation');
  assert.equal(g.geometry.kind(), 'pdf');
  assert.deepEqual(g.geometry.snapshot(), { v: 1, view: 'pdf', tp: { on: true, mode: 'both', mark: null }, at: { page: 5, rel: 0.4 } });
  assert.equal(await g.geometry.applyCross(syncedBoth), true);
  assert.deepEqual(placedPdf, [{ page: 4, rel: 0.2 }]);

  // 3. Per-device zh restoring a position saved by a src device (tp.on: true, mark: null, view: 'pdf'):
  //    opens translation in zh with mark=null and returns null so reading.js runs applyCross -> placePage.
  g.geometry.resetCache();
  assert.deepEqual(g.geometry.snapshot().tp, { on: false, mode: 'zh' });
  pref = 'zh';
  const fromSrcDevice = { v: 1, view: 'pdf', tp: { on: true, mode: 'both', mark: null }, at: { page: 5, rel: 0.4 } };
  assert.equal(await g.geometry.restoreTranslate(fromSrcDevice, () => true), null);
  assert.equal(applyCalls.length, 1);
  assert.equal(applyCalls[0].mode, 'zh');
  assert.equal(applyCalls[0].mark, null);
  assert.equal(g.geometry.kind(), 'tp');
  assert.equal(await g.geometry.applyCross(fromSrcDevice), true);
  assert.deepEqual(placedTpPages, [{ page: 5, rel: 0.4 }]);
});

test('popout: popOut opens about:blank synchronously, hands off the snapshot once and renders NO stub in the main window', async (t) => {
  const h = harness(t);
  const storage = createFakeStorage();
  storage.setItem('pop:h:stale', '{}');
  storage.setItem('pop:geom', JSON.stringify({ x: 5, y: 6, w: 900, h: 700 }));
  const main = h.make({ storage, current: { rel: 'docs/a.pdf', name: 'a.pdf' }, dirValue: 'docs' });
  const pending = main.popout.popOut();
  assert.equal(main.win.opened.length, 1, 'the window opens inside the click call stack');
  const [child] = main.win.opened;
  assert.deepEqual([child.url, child.target, child.features], ['about:blank', '_blank', 'popup,width=900,height=700,left=5,top=6']);
  assert.equal(child.replaced, null);
  assert.equal(await pending, true);
  const url = new URL(child.replaced);
  assert.equal(url.pathname, '/');
  const q = url.searchParams;
  assert.match(main.popout.hostId, /^[0-9a-f]{32}$/);
  assert.equal(main.win.sessionStorage.getItem('pop:host'), main.popout.hostId);
  assert.deepEqual([q.get('pop'), q.get('host'), q.get('dir'), q.get('path'), q.get('name')],
    ['1', main.popout.hostId, 'docs', 'docs/a.pdf', 'a.pdf']);
  const nonce = q.get('h');
  assert.ok(nonce);
  assert.equal(storage.getItem('pop:h:stale'), null);
  assert.deepEqual(JSON.parse(storage.getItem(`pop:h:${nonce}`)), { rel: 'docs/a.pdf', pos: PDF_POS });
  assert.deepEqual(JSON.parse(storage.getItem('pop:pre')), { rel: 'docs/a.pdf', view: 'pdf', tp: PDF_POS.tp });
  assert.deepEqual(main.reading.calls, [['flush'], ['close', true]]);
  assert.equal(main.popout.popped, true);
  assert.deepEqual(main.poppedLog, [true]);
  assert.equal(stubOf(main.stubHost), null, 'the main window must never show a popout stub banner');
  assert.equal(await main.popout.popOut(), true);
  assert.equal(main.win.opened.length, 1, 'a second click focuses instead of opening');
  assert.equal(child.focused, 1);

  const blocked = h.make({ current: { rel: 'b.txt', name: 'b.txt' } });
  blocked.win.blockPopups = true;
  assert.equal(await blocked.popout.popOut(), false);
  assert.deepEqual(blocked.toasts, ['新窗口被浏览器拦截']);
  assert.deepEqual([blocked.popout.popped, blocked.reading.calls, stubOf(blocked.stubHost)], [false, [], null]);

  const noChannel = h.make({ channel: false, current: { rel: 'c.txt', name: 'c.txt' } });
  assert.equal(noChannel.popout.available, false);
  assert.equal(await noChannel.popout.popOut(), false);
  assert.deepEqual(noChannel.toasts, ['此浏览器无法打开独立窗口（不支持 BroadcastChannel）']);
  assert.equal(noChannel.win.opened.length, 0);
});

test('popout: main boot yields to a live popout and restores the last document only after 300 ms of silence', async (t) => {
  const h = harness(t);
  const peer = h.bus.peer();
  const live = h.make();
  const booting = live.popout.boot();
  await settle();
  assert.deepEqual(peer.seen, [{ t: 'ping' }]);
  peer.send({ t: 'here', rel: 'x.pdf', name: 'X' });
  await settle();
  await booting;
  assert.equal(live.popout.popped, true);
  assert.deepEqual(live.poppedLog, [true]);
  assert.deepEqual(live.reading.calls, []);
  peer.channel.close();

  const quiet = h.make();
  const waiting = quiet.popout.boot();
  h.clock.advance(299);
  await settle();
  assert.deepEqual(quiet.reading.calls, [], 'no restore before the 300 ms window ends');
  h.clock.advance(1);
  await settle();
  await waiting;
  assert.deepEqual(quiet.reading.calls, [['restoreLast']]);
  assert.equal(quiet.popout.popped, false);
  await quiet.popout.boot();
  assert.deepEqual(quiet.reading.calls, [['restoreLast']], 'boot runs once');

  const solo = h.make({ channel: false });
  await solo.popout.boot();
  assert.deepEqual(solo.reading.calls, [['restoreLast']]);
});

test('popout: the popout consumes the hand-off once, reports here/alive and says gone on pagehide', async (t) => {
  const h = harness(t);
  const storage = createFakeStorage();
  const pos = { v: 1, view: 'md', tp: { on: false, mode: 'zh' }, at: { sig: 'Section', rel: 0.1 } };
  storage.setItem('pop:h:n1', JSON.stringify({ rel: 'docs/a.md', pos }));
  const peer = h.bus.peer();
  const pop = h.make({ storage, search: '?pop=1&host=H1&dir=docs&path=docs%2Fa.md&name=A&h=n1', dirValue: 'docs' });
  assert.equal(pop.popout.isPopout, true);
  assert.equal(pop.popout.hostId, 'H1');
  await pop.popout.boot();
  await settle();
  assert.deepEqual(pop.reading.calls, [['open', 'docs/a.md', 'A', { pos }]]);
  assert.equal(storage.getItem('pop:h:n1'), null);
  assert.equal(new URLSearchParams(pop.win.location.search).has('h'), false);
  assert.equal(new URLSearchParams(pop.win.location.search).get('path'), 'docs/a.md');
  assert.deepEqual(pop.dirCalls, ['docs']);
  assert.deepEqual(peer.seen.map((m) => [m.t, m.rel]), [['here', null], ['here', 'docs/a.md']]);
  h.clock.advance(2000);
  await settle();
  assert.deepEqual(peer.seen.at(-1), { t: 'alive', rel: 'docs/a.md', name: 'A', dir: 'docs' });
  pop.win.dispatch('pagehide');
  await settle();
  assert.deepEqual(peer.seen.at(-1), { t: 'gone', why: 'closed', rel: 'docs/a.md', name: 'A', pos: PDF_POS, dir: 'docs' });
  assert.deepEqual(JSON.parse(storage.getItem('pop:geom')), { x: 10, y: 20, w: 1280, h: 800 });

  // A reload of the same popout reads the server position: the hand-off is not reused.
  const reloaded = h.make({ storage, search: pop.win.location.search, dirValue: 'docs' });
  await reloaded.popout.boot();
  assert.deepEqual(reloaded.reading.calls, [['open', 'docs/a.md', 'A', undefined]]);
});

test('popout: heartbeat silence pings once and only a missing reply ends the popped state', async (t) => {
  const h = harness(t);
  const peer = h.bus.peer();
  const main = h.make();
  await main.popout.popOut();
  peer.send({ t: 'alive', rel: 'b.pdf', name: 'B' });
  await settle();
  h.clock.advance(5999);
  await settle();
  assert.equal(peer.seen.some((m) => m.t === 'ping'), false);
  h.clock.advance(1);
  await settle();
  assert.deepEqual(peer.seen.filter((m) => m.t === 'ping').length, 1);
  h.clock.advance(1499);
  await settle();
  assert.equal(main.popout.popped, true);
  h.clock.advance(1);
  await settle();
  assert.equal(main.popout.popped, false);
  assert.deepEqual(main.poppedLog, [true, false]);
  assert.equal(stubOf(main.stubHost), null);
  const [kind, rel, name, opts] = main.reading.calls.at(-1);
  assert.deepEqual([kind, rel, name, opts.pos], ['open', 'b.pdf', 'B', undefined]);
  assert.equal(typeof opts.mapPos, 'function');

  // Negative control: a popout that answers the ping keeps the main window popped.
  const answering = h.bus.peer();
  answering.channel.addEventListener('message', (event) => {
    if (event.data.t === 'ping') answering.send({ t: 'here', rel: 'b.pdf', name: 'B' });
  });
  const kept = h.make();
  await kept.popout.popOut();
  h.clock.advance(6000);
  await settle();
  h.clock.advance(1500);
  await settle();
  assert.equal(kept.popout.popped, true);
});

test('popout: gone{closed} waits 400 ms with a window reference and 1.5 s without one', async (t) => {
  const h = harness(t);
  const peer = h.bus.peer();
  const withRef = h.make();
  await withRef.popout.popOut();
  const [child] = withRef.win.opened;
  peer.send({ t: 'gone', why: 'closed', rel: 'r.pdf', name: 'R', pos: PDF_POS });
  await settle();
  h.clock.advance(400);
  await settle();
  assert.equal(withRef.popout.popped, true, 'an open window reference means the popout only reloaded');
  peer.send({ t: 'gone', why: 'closed', rel: 'd.pdf', name: 'D', pos: PDF_POS });
  await settle();
  child.closed = true;
  h.clock.advance(399);
  await settle();
  assert.equal(withRef.popout.popped, true);
  h.clock.advance(1);
  await settle();
  assert.equal(withRef.popout.popped, false);
  assert.deepEqual(withRef.reading.calls.at(-1).slice(0, 3), ['open', 'd.pdf', 'D']);
  assert.deepEqual(withRef.reading.calls.at(-1)[3].pos, PDF_POS);
  peer.channel.close();

  const second = h.bus.peer();
  const noRef = h.make();
  const booting = noRef.popout.boot();
  await settle();
  second.send({ t: 'here', rel: 'e.pdf', name: 'E' });
  await settle();
  await booting;
  assert.equal(noRef.popout.popped, true);
  second.send({ t: 'gone', why: 'closed', rel: 'e.pdf', name: 'E', pos: null });
  await settle();
  h.clock.advance(1000);
  second.send({ t: 'here', rel: 'e.pdf', name: 'E' });
  await settle();
  h.clock.advance(500);
  await settle();
  assert.equal(noRef.popout.popped, true, 'a reloaded popout says here before the recheck');
  second.send({ t: 'gone', why: 'closed', rel: 'e.pdf', name: 'E', pos: null });
  await settle();
  h.clock.advance(1499);
  await settle();
  assert.equal(noRef.popout.popped, true);
  h.clock.advance(1);
  await settle();
  assert.equal(noRef.popout.popped, false);
  assert.deepEqual(noRef.reading.calls.at(-1).slice(0, 3), ['open', 'e.pdf', 'E']);
});

test('popout: pull retires the popout with its snapshot, the stub can claim the preview back after yield', async (t) => {
  const h = harness(t);
  const storage = createFakeStorage();
  const main = h.make({ storage, current: { rel: 'c.pdf', name: 'c.pdf' } });
  await main.popout.popOut();
  const [child] = main.win.opened;
  const search = new URL(child.replaced).search;
  const pop = h.make({ storage, search });
  await pop.popout.boot();
  await settle();
  assert.deepEqual(pop.reading.calls[0], ['open', 'c.pdf', 'c.pdf', { pos: PDF_POS }]);

  const pulling = main.popout.pull();
  await settle();
  await pulling;
  await settle();
  assert.equal(main.popout.popped, false);
  assert.equal(child.closed, true);
  assert.equal(pop.win.closeCalls, 1);
  assert.equal(pop.popout.retired, true);
  const [kind, rel, name, opts] = main.reading.calls.at(-1);
  assert.deepEqual([kind, rel, name, opts.pos], ['open', 'c.pdf', 'c.pdf', PDF_POS]);
  assert.deepEqual(opts.mapPos({ tp: { on: true, mode: 'both' }, at: { page: 2, rel: 0.3 } }),
    { v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 2, rel: 0.3 } });
  assert.equal(stubOf(pop.stubHost), null);
  h.clock.advance(300);
  await settle();
  assert.equal(stubOf(pop.stubHost).textContent,
    '预览已移回主窗口 · 关闭此窗口：⌘W在此窗口继续');
  assert.deepEqual(pop.reading.calls.at(-1), ['close', true]);
  assert.equal(pop.win.document.title, '预览 · 已移回主窗口');

  stubButton(pop.stubHost).click();
  await settle(10);
  assert.equal(stubOf(pop.stubHost), null);
  assert.equal(pop.popout.retired, false);
  assert.equal(main.popout.popped, true);
  assert.deepEqual(main.reading.calls.slice(-2), [['flush'], ['close', true]]);
  assert.deepEqual(pop.reading.calls.at(-1), ['open', 'c.pdf', 'c.pdf', undefined]);
});

test('popout: openInPopout resolves on the popout receipt; syncUrl tracks the current document', async (t) => {
  const h = harness(t);
  const main = h.make();
  await main.popout.popOut();
  const pop = h.make({ search: '?pop=1&host=H2', dirValue: 'notes' });
  await pop.popout.boot();
  const receipt = await main.popout.openInPopout('notes/n.md', 'n.md', { cloud: true });
  assert.deepEqual(receipt, { t: 'opened', rel: 'notes/n.md' });
  assert.deepEqual(pop.reading.calls.at(-1), ['open', 'notes/n.md', 'n.md', { cloud: true }]);
  pop.popout.syncUrl();
  pop.popout.syncUrl({ relPath: 'notes' });
  assert.deepEqual(Object.fromEntries(new URLSearchParams(pop.win.location.search)),
    { pop: '1', host: 'H2', path: 'notes/n.md', name: 'n.md', dir: 'notes' });
  pop.reading.setCurrent(null);
  pop.popout.syncUrl();
  assert.deepEqual(Object.fromEntries(new URLSearchParams(pop.win.location.search)), { pop: '1', host: 'H2', dir: 'notes' });
  const before = main.win.history.calls.length;
  main.popout.syncUrl();
  assert.equal(main.win.history.calls.length, before, 'the main window never rewrites its address');
});

test('popout: dispose releases every timer, waiter, listener, channel and stub', async (t) => {
  const h = harness(t);
  const main = h.make();
  await main.popout.popOut();
  const pendingOpen = main.popout.openInPopout('x.md', 'x.md');
  const pop = h.make({ search: '?pop=1&host=H3' });
  await pop.popout.boot();
  pop.win.dispatch('resize');
  assert.ok(h.clock.pendingCount > 0, 'negative control: timers exist before dispose');
  assert.equal(pop.win.listenerCount('pagehide'), 1);
  assert.equal(pop.win.listenerCount('resize'), 1);
  const channels = [...h.bus.members];
  assert.ok(channels.every((channel) => channel.listeners.size === 1));
  main.popout.dispose();
  pop.popout.dispose();
  assert.equal(h.clock.pendingCount, 0);
  assert.equal(pop.win.listenerCount('pagehide'), 0);
  assert.equal(pop.win.listenerCount('resize'), 0);
  assert.ok(channels.every((channel) => channel.closed && channel.listeners.size === 0));
  assert.equal(stubOf(main.stubHost), null);
  assert.equal(await pendingOpen, null);
  assert.equal(await main.popout.popOut(), false);
});

test('S-29 & S-30: popout bridges preview-explain-ask/ack and reattach/reattached/sessions-refresh over ws-pop', async (t) => {
  const h = harness(t);
  const receivedExplain = [];
  const receivedReattach = [];
  let popSessionsRefreshed = 0;
  let mainSessionsRefreshed = 0;
  const mainWin = popWindow({ search: '', storage: createFakeStorage() });
  const mainPop = createPreviewPopout({
    window: mainWin,
    document: mainWin.document,
    storage: mainWin.localStorage,
    sessionStorage: mainWin.sessionStorage,
    channelFactory: h.bus.factory,
    timers: h.clock,
    now: () => h.clock.now,
    reading: fakeReading(null).hooks,
    onExplainAsk: (ctx) => { receivedExplain.push(ctx); return true; },
    onReattach: async (project) => { receivedReattach.push(project); return { ok: true, mode: 'switched', index: 3 }; },
    onSessionsRefresh: () => { mainSessionsRefreshed += 1; },
  });
  await mainPop.popOut();
  const popWin = popWindow({ search: `?pop=1&host=${mainPop.hostId}`, storage: createFakeStorage() });
  const popPop = createPreviewPopout({
    window: popWin,
    document: popWin.document,
    storage: popWin.localStorage,
    sessionStorage: popWin.sessionStorage,
    channelFactory: h.bus.factory,
    timers: h.clock,
    now: () => h.clock.now,
    reading: fakeReading(null).hooks,
    onSessionsRefresh: () => { popSessionsRefreshed += 1; },
  });
  await popPop.boot();

  const askOk = await popPop.askExplain({ selected_text: 'theorem 1', preview_ref: { kind: 'workspace_file', rel_path: 'a.pdf' } });
  assert.equal(askOk, true);
  assert.equal(receivedExplain.length, 1);
  assert.equal(receivedExplain[0].selected_text, 'theorem 1');

  const reattachRes = await popPop.reattach({ rel: 'proj', sid: 'sid-7', name: 'proj' });
  assert.equal(reattachRes.ok, true);
  assert.equal(reattachRes.mode, 'switched');
  assert.equal(reattachRes.index, 3);
  assert.deepEqual(receivedReattach, [{ rel: 'proj', sid: 'sid-7', name: 'proj' }]);

  mainPop.notifySessionsChanged();
  await settle();
  assert.equal(popSessionsRefreshed, 1);
  popPop.notifySessionsChanged();
  await settle();
  assert.equal(mainSessionsRefreshed, 1);

  mainPop.dispose();
  popPop.dispose();
});

/* ── framehelper.js (classic script) ──────────────────────────────────── */

const FRAME_HELPER_SOURCE = readFileSync(new URL('../framehelper.js', import.meta.url), 'utf8');

function frameEnv({ topLevel = false } = {}) {
  const clock = createFakeTimers();
  const doc = createFakeDocument();
  const listeners = new Map();
  const posted = [];
  const rafs = [];
  const parent = { postMessage(data, origin) { posted.push({ data: JSON.parse(JSON.stringify(data)), origin }); } };
  const win = {
    innerHeight: 1000,
    innerWidth: 800,
    scrollY: 0,
    scrolls: [],
    scrollTo(options) { win.scrolls.push(JSON.parse(JSON.stringify(options))); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of [...(listeners.get(type) ?? [])]) fn({ type, ...event });
    },
    listenerTotal() { let n = 0; for (const set of listeners.values()) n += set.size; return n; },
    getSelection: () => null,
  };
  win.parent = topLevel ? win : parent;
  let anchor = null;
  doc.elementFromPoint = () => anchor;
  vm.runInNewContext(FRAME_HELPER_SOURCE, {
    window: win,
    document: doc,
    requestAnimationFrame: (fn) => { rafs.push(fn); return rafs.length; },
    setTimeout: (fn, ms) => clock.setTimeout(fn, ms),
    clearTimeout: (id) => clock.clearTimeout(id),
    Date: { now: () => clock.now },
    NodeFilter: { SHOW_TEXT: 4 },
  });
  const el = (tag, { cls, text, attrs = {} } = {}, ...children) => {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    for (const child of children) node.appendChild(child);
    return node;
  };
  const fromParent = (data) => win.dispatch('message', { source: parent, data });
  const runRaf = () => { for (const fn of rafs.splice(0)) fn(); };
  return {
    win, doc, posted, parent, clock, el, fromParent, runRaf,
    setAnchor(node) { anchor = node; },
    sent: () => posted.map(({ data }) => data),
  };
}

function frameDocument(env) {
  const { el, doc } = env;
  const intro = el('p', { text: 'Intro paragraph about stable placement.' });
  const code = el('pre', { text: 'code block' });
  const cellText = el('p', { text: 'Notebook cell body text here.' });
  const cell = el('div', { cls: 'jp-Cell' }, cellText);
  const hiddenTemplate = el('template', {}, el('p', { text: 'template paragraph' }));
  const inline = el('span', {}, el('h2', { text: 'Heading inside inline' }));
  const wrapper = el('div', {}, intro, el('script', { text: 'ignored()' }), code);
  for (const node of [wrapper, cell, hiddenTemplate, inline]) doc.body.appendChild(node);
  return { wrapper, intro, code, cell, cellText, hiddenTemplate, inline };
}

test('framehelper: a top-level document stays inert', () => {
  const env = frameEnv({ topLevel: true });
  assert.equal(env.win.listenerTotal(), 0);
  assert.equal(env.doc.listenerCount(), 0);
  env.win.dispatch('DOMContentLoaded');
  assert.deepEqual(env.posted, []);
});

test('framehelper: marks blocks (one per notebook cell, skipping script/template) and reports ready', () => {
  const env = frameEnv();
  const nodes = frameDocument(env);
  env.win.dispatch('DOMContentLoaded');
  assert.deepEqual(env.posted, [{ data: { ws: 'fh', t: 'ready', blocks: 5 }, origin: '*' }]);
  const index = (node) => node.getAttribute('data-ws-b');
  assert.deepEqual([nodes.wrapper, nodes.intro, nodes.code, nodes.cell].map(index), ['0', '1', '2', '3']);
  assert.equal(index(nodes.cellText), null, 'a notebook cell is one block');
  assert.equal(index(nodes.hiddenTemplate.children[0]), null);
  assert.equal(index(nodes.inline), null);
  assert.equal(index(nodes.inline.children[0]), '4');
});

test('framehelper: goto by index and by signature scrolls at the 35% line and acknowledges', () => {
  const env = frameEnv();
  const nodes = frameDocument(env);
  env.win.dispatch('DOMContentLoaded');
  nodes.intro.getBoundingClientRect = () => ({ top: 300, height: 200, bottom: 500, left: 0, right: 600, width: 600 });
  env.setAnchor(nodes.intro);
  env.fromParent({ ws: 'fh', t: 'goto', id: 7, b: 1, rel: 0.5 });
  assert.deepEqual(env.win.scrolls.at(-1), { top: 50, behavior: 'instant' });
  assert.deepEqual(env.sent().slice(-2), [
    { ws: 'fh', t: 'pos', b: 1, rel: 0.25, sig: 'Intro paragraph about stable placement.', source: 'prog' },
    { ws: 'fh', t: 'goto_ack', id: 7, ok: true },
  ]);
  nodes.cell.getBoundingClientRect = () => ({ top: 900, height: 100, bottom: 1000, left: 0, right: 600, width: 600 });
  env.fromParent({ ws: 'fh', t: 'goto', id: 8, sig: 'NOTEBOOK cell body', rel: 0 });
  assert.deepEqual(env.win.scrolls.at(-1), { top: 550, behavior: 'instant' });
  assert.deepEqual(env.sent().at(-1), { ws: 'fh', t: 'goto_ack', id: 8, ok: true });
  const scrolls = env.win.scrolls.length;
  for (const [id, data] of [[9, { sig: 'absent words entirely' }], [10, { sig: 'tiny' }], [11, { b: 99 }]]) {
    env.fromParent({ ws: 'fh', t: 'goto', id, ...data });
    assert.deepEqual(env.sent().at(-1), { ws: 'fh', t: 'goto_ack', id, ok: false });
  }
  env.doc.documentElement.clientHeight = 0;
  env.fromParent({ ws: 'fh', t: 'goto', id: 12, b: 1 });
  assert.deepEqual(env.sent().at(-1), { ws: 'fh', t: 'goto_ack', id: 12, ok: false });
  assert.equal(env.win.scrolls.length, scrolls, 'failed gotos never scroll');
  env.fromParent({ ws: 'fh', t: 'measure' });
  assert.deepEqual(env.sent().at(-1).source, 'prog');
});

test('framehelper: only the parent may command the frame (negative control)', () => {
  const env = frameEnv();
  frameDocument(env);
  env.win.dispatch('DOMContentLoaded');
  const before = env.posted.length;
  env.win.dispatch('message', { source: env.win, data: { ws: 'fh', t: 'goto', id: 1, b: 1 } });
  env.win.dispatch('message', { source: {}, data: { ws: 'fh', t: 'measure' } });
  env.fromParent({ ws: 'other', t: 'goto', id: 2, b: 1 });
  env.fromParent(null);
  assert.equal(env.posted.length, before);
  assert.deepEqual(env.win.scrolls, []);
  env.fromParent({ ws: 'fh', t: 'goto', id: 3, b: 1 });
  assert.equal(env.posted.length, before + 1, 'the same command from the parent is answered');
});

test('framehelper: links are intercepted and user scrolling reports user positions', () => {
  const env = frameEnv();
  const nodes = frameDocument(env);
  env.win.dispatch('DOMContentLoaded');
  const click = (href) => {
    const a = env.el('a', { attrs: { href } });
    a.href = href;
    const event = env.doc.dispatch('click', { target: a, stopPropagation() { this.stopped = true; } });
    return event;
  };
  const start = env.posted.length;
  const hash = click('#section-2');
  assert.equal(hash.defaultPrevented, false);
  assert.equal(env.posted.length, start);
  assert.equal(click('https://example.test/page').defaultPrevented, true);
  assert.deepEqual(env.sent().at(-1), { ws: 'fh', t: 'ext', url: 'https://example.test/page' });
  click('chapter/next.html');
  assert.deepEqual(env.sent().at(-1), { ws: 'fh', t: 'open', rel: 'chapter/next.html' });
  const count = env.posted.length;
  assert.equal(click('mailto:someone@example.test').defaultPrevented, true);
  assert.equal(env.posted.length, count, 'other schemes are dropped');

  env.setAnchor(nodes.intro);
  env.win.dispatch('wheel', { isTrusted: false });
  assert.equal(env.posted.length, count, 'synthetic gestures are ignored');
  env.win.dispatch('wheel', { isTrusted: true });
  assert.deepEqual(env.sent().at(-1), { ws: 'fh', t: 'gesture' });
  env.clock.advance(1000);
  env.win.dispatch('scroll');
  env.runRaf();
  assert.equal(env.sent().at(-1).source, 'user');
  env.win.dispatch('scroll');
  assert.equal(env.clock.pendingCount, 1, 'a scroll inside 150 ms schedules one trailing report');
  env.clock.advance(150);
  env.runRaf();
  assert.equal(env.sent().at(-1).t, 'pos');
  env.win.dispatch('scrollend');
  assert.equal(env.sent().at(-1).source, 'user');
  env.fromParent({ ws: 'fh', t: 'measure' });
  assert.equal(env.sent().at(-1).source, 'prog', 'scrollend ends the user gesture');
});

/* ── cross-module contract and the integrated reading surface ───────────────────────────── */

test('framehelper output round-trips through validateFrameMessage for the same generation', () => {
  const env = frameEnv();
  const nodes = frameDocument(env);
  env.win.dispatch('DOMContentLoaded');
  nodes.intro.getBoundingClientRect = () => ({ top: 300, height: 200, bottom: 500, left: 0, right: 600, width: 600 });
  env.setAnchor(nodes.intro);
  env.fromParent({ ws: 'fh', t: 'goto', id: 7, b: 1, rel: 0.5 });
  env.win.dispatch('wheel', { isTrusted: true });
  const link = env.el('a', { attrs: { href: 'chapter/next.html' } });
  link.href = 'chapter/next.html';
  env.doc.dispatch('click', { target: link, stopPropagation() {} });
  const source = {};
  const types = [];
  for (const data of env.sent()) {
    const verdict = validateFrameMessage({ source, origin: 'null', data },
      { expectedSource: source, expectedGeneration: 1, readyGeneration: 1 });
    assert.equal(verdict.valid, true, JSON.stringify(data));
    types.push(verdict.payload.t);
  }
  assert.deepEqual(types, ['ready', 'pos', 'goto_ack', 'gesture', 'open']);
  assert.doesNotMatch(FRAME_HELPER_SOURCE, /^\s*(?:import|export)\b|\b(?:localStorage|sessionStorage|fetch|innerHTML)\b/m,
    'the frame side is a self-contained classic script without storage, network or markup injection');
});

function surfaceApi(calls, { openReply, list = [], lastReply = { rel: null } } = {}) {
  return createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      calls.push([path, body]);
      if (path === '/api/preview/open' && init?.method === 'POST') {
        const item = { id: 'n1', rel: body.rel, name: body.name, rev: 1 };
        return jsonResponse({ ok: true, rev: 2, last_active_id: 'n1', items: [item], item });
      }
      if (path === '/api/preview/open') return jsonResponse({ ok: true, rev: 1, last_active_id: list[0]?.id ?? null, items: list });
      if (path === '/api/read' && body?.open) return jsonResponse(openReply);
      if (path === '/api/read' && body?.last) return jsonResponse(lastReply);
      if (path === '/api/read') return jsonResponse({ ok: true, t: 8, doc: 'D7' });
      return jsonResponse({ ok: true, states: {} });
    },
  });
}

test('surface: a mounted Markdown preview holds while restoring, saves gesture-driven scrolls, beacons on pagehide, and disposes cleanly', async (t) => {
  const clock = createFakeTimers().install();
  t.after(() => clock.uninstall());
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const beacons = [];
  win.navigator.sendBeacon = (url, blob) => { beacons.push([url, blob]); return true; };
  const calls = [];
  const missing = { v: 1, view: 'md', tp: { on: false, mode: 'zh' }, at: { sig: 'A paragraph that is nowhere here', rel: 0.1 } };
  const api = surfaceApi(calls, { openReply: { pos: missing, t: 7, doc: 'D7', ver: 'v7', meta: 'm7' } });
  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  doc.body.appendChild(filesHost);
  doc.body.appendChild(previewHost);
  let view;
  const openFiles = createOpenFilesController({ api, onStateChange: (s) => view?.renderOpenStrip(s) });
  const readingSync = createReadingSync({
    api, watch: false, openFiles, storage: win.localStorage, timers: clock, now: () => clock.now, raf: (fn) => clock.setTimeout(fn, 16),
  });
  t.after(() => readingSync.close());
  const markdownDom = { toNodes(src) { const p = doc.createElement('p'); p.textContent = src.split('\n').at(-1); return p; } };
  view = mountFilesPreviewView({
    filesContainer: filesHost, previewContainer: previewHost, browser: createFileBrowser({ api }), openFiles,
    reloader: createPreviewReloadController({ onCommit: () => view?.renderPreviewContent() }), readingSync,
    loadFileSource: async () => ({ kind: 'text', text: '# Notes\n\nFirst paragraph of the notes.', markdown: true, ver: 'v7', meta: 'm7' }),
    markdownDom, document: doc, window: win, storage: win.localStorage, fetch: async () => jsonResponse({}),
  });
  t.after(() => view.dispose());
  const counts = () => ['message', 'pagehide', 'focus', 'pageshow'].map((type) => win.listenerCount(type))
    .concat(doc.listenerCount('visibilitychange'), view.elements.previewRoot.listenerCount());
  const baseline = counts();
  const bus = createBus();
  const surface = wireReadingSurface({
    document: doc, window: win, view, readingSync, openFiles, isDetachedSurface: false, timers: clock, now: () => clock.now,
    channelFactory: bus.factory,
  });
  const control = (action) => findAll(view.elements.previewHeader, (n) => n.getAttribute?.('data-action') === action)[0] ?? null;
  assert.equal(control('preview-follow').textContent, '跟读：开');
  assert.ok(control('preview-pop'), 'the main window offers the separate window');
  assert.equal(control('preview-dock'), null);

  await view.openAndReloadDocument('notes.md', 'notes.md');
  await drain();
  assert.deepEqual(calls.find(([path, body]) => path === '/api/read' && body.open)[1], { open: { rel: 'notes.md', name: 'notes.md', no_ptr: true } });
  assert.equal(win.sessionStorage.getItem('ws_pv_active'), 'n1');
  assert.equal(win.localStorage.getItem('ws_pv_active'), 'n1');
  const hold = () => findAll(view.elements.previewBody, (n) => n.getAttribute?.('data-role') === 'reading-hold')[0] ?? null;
  assert.ok(hold(), 'an unplaced position holds the view behind the restoring overlay');
  assert.equal(readingSync.state.restored, false);
  findAll(hold(), (n) => n.tagName === 'BUTTON')[0].click();
  assert.equal(hold(), null);
  assert.equal(readingSync.state.restored, true, '"Start from here" opens the save gate');

  const root = view.elements.previewRoot;
  const pane = view.elements.renderedPane;
  root.dispatch('scroll', { target: pane });
  await drain();
  clock.advance(1000);
  await drain();
  assert.equal(calls.filter(([path, body]) => path === '/api/read' && body.save).length, 0, 'scrolling without a gesture never saves');
  root.dispatch('pointerdown', { target: pane });
  root.dispatch('scroll', { target: pane });
  win.dispatch('pagehide');
  assert.equal(beacons.length, 1);
  assert.equal(beacons[0][0], '/api/read');
  const expected = { rel: 'notes.md', pos: { v: 1, view: 'md', tp: { on: false, mode: 'zh' }, at: { sig: 'First paragraph of the notes.', rel: 0.35 } },
    base: 7, doc: 'D7', ver: 'v7' };
  assert.deepEqual(JSON.parse(await beacons[0][1].text()), { save: expected });
  clock.advance(800);
  await drain();
  assert.deepEqual(calls.filter(([path, body]) => path === '/api/read' && body.save).map(([, body]) => body.save), [expected]);

  const frame = view.elements.previewFrame;
  const framePosts = [];
  frame.setAttribute('data-generation', '5');
  frame.contentWindow = { postMessage: (data, origin) => framePosts.push([data, origin]) };
  win.dispatch('message', { source: {}, origin: 'null', data: { ws: 'fh', t: 'ready', blocks: 2 } });
  assert.deepEqual(framePosts, [], 'a message from another window is ignored');
  win.dispatch('message', { source: frame.contentWindow, origin: 'null', data: { ws: 'fh', t: 'ready', blocks: 2 } });
  assert.deepEqual(framePosts, [[{ ws: 'fh', t: 'measure' }, '*']]);
  assert.equal(surface.frame.ready, true);

  control('preview-follow').click();
  assert.equal(control('preview-follow').textContent, '跟读：关');
  assert.equal(win.localStorage.getItem('ws_pv_follow'), '0');

  surface.dispose();
  assert.deepEqual(counts(), baseline, 'every listener is removed');
  assert.equal(control('preview-follow'), null);
  assert.equal(control('preview-pop'), null);
  assert.equal(bus.members.size, 0, 'the popout channel is closed');
});

function bootView(doc) {
  const make = (tag, cls) => {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    return node;
  };
  const previewRoot = make('div');
  const previewHeader = make('div');
  const previewBody = make('div', 'pv-body');
  const sourcePre = make('pre');
  const renderedPane = make('div');
  const previewFrame = make('iframe');
  for (const node of [sourcePre, renderedPane, previewFrame]) previewBody.appendChild(node);
  previewRoot.appendChild(previewHeader);
  previewRoot.appendChild(previewBody);
  doc.body.appendChild(previewRoot);
  const opened = [];
  let interceptor = null;
  const view = {
    activeDocument: null, previewMode: 'source', pdfView: null, reloading: false,
    elements: { previewRoot, previewHeader, previewBody, previewFrame, sourcePre, renderedPane },
    async openAndReloadDocument(rel, name, opts) {
      if (interceptor?.(rel, name, opts ?? {})) return null;
      opened.push([rel, name]);
      return { status: 'committed' };
    },
    closeDocument() {},
    checkPreviewUpdate: () => null,
    setOpenInterceptor(fn) { interceptor = fn; },
  };
  return { view, opened };
}

test('surface popout: opening, directory-only browsing and reload each preserve the other URL coordinate', async (t) => {
  const clock = createFakeTimers().install();
  t.after(() => clock.uninstall());
  const storage = createFakeStorage();
  const hand = { v: 1, view: 'md', tp: { on: false, mode: 'zh' }, at: null };
  storage.setItem('pop:h:one', JSON.stringify({ rel: 'manual.md', pos: hand }));

  function mount(search) {
    const win = popWindow({ search, storage });
    const doc = win.document;
    const { view, opened } = bootView(doc);
    const listeners = new Set();
    const events = [];
    let firstOpen;
    let directory = '';
    let finishBrowse;
    let finishOpen;
    view.onDirectoryChange = (fn) => { listeners.add(fn); return () => listeners.delete(fn); };
    const browse = (relPath) => {
      directory = relPath;
      for (const fn of listeners) fn({ relPath });
    };
    const api = surfaceApi([], { openReply: { pos: null, t: 7 } });
    const openFiles = createOpenFilesController({ api });
    const readingSync = createReadingSync({ api, watch: false, openFiles, timers: clock, now: () => clock.now });
    view.openAndReloadDocument = (rel, name, opts) => new Promise((resolve) => {
      firstOpen = opts;
      opened.push([rel, name]);
      finishOpen = async () => { await readingSync.beginDocument(rel, name); resolve(); };
    });
    const surface = wireReadingSurface({
      document: doc, window: win, view, openFiles, readingSync, timers: clock, now: () => clock.now,
      dir: {
        get: () => directory,
        set: (rel) => new Promise((resolve) => {
          events.push(['browse', rel, storage.getItem('pop:h:one')]);
          finishBrowse = () => { browse(rel); resolve(); };
        }),
      },
    });
    t.after(() => { surface.dispose(); readingSync.close(); });
    return { win, surface, events, opened, listeners, browse,
      query: () => Object.fromEntries(new URLSearchParams(win.location.search)),
      finishBrowse: () => finishBrowse(), finishOpen: () => finishOpen(), firstOpen: () => firstOpen,
    };
  }

  const pop = mount('?pop=1&host=h&path=manual.md&name=manual.md&dir=first&h=one');
  const first = pop.surface.restoreLast();
  await drain();
  assert.deepEqual(pop.events, [['browse', 'first', null]], 'the hand-off is consumed before browsing');
  assert.deepEqual(pop.firstOpen(), { pos: hand });
  pop.finishBrowse();
  assert.equal(pop.query().path, 'manual.md', 'a directory commit must not erase the pending file');
  await pop.finishOpen();
  await first;
  pop.browse('sub dir');
  assert.deepEqual(pop.query(), { pop: '1', host: 'h', path: 'manual.md', name: 'manual.md', dir: 'sub dir' });
  assert.deepEqual(pop.opened, [['manual.md', 'manual.md']], 'directory-only browsing did not reopen the file');

  const reload = mount(pop.win.location.search);
  const second = reload.surface.restoreLast();
  await drain();
  assert.deepEqual(reload.events, [['browse', 'sub dir', null]]);
  assert.deepEqual(reload.opened, [['manual.md', 'manual.md']]);
  assert.equal(reload.firstOpen(), undefined, 'the hand-off is not replayed on reload');
  await reload.finishOpen();
  assert.equal(reload.query().dir, 'sub dir', 'the file commit must not overwrite the pending directory');
  reload.finishBrowse();
  await second;
  reload.browse('');
  assert.equal(reload.query().dir, undefined, 'root navigation clears the query directory');
  assert.equal(reload.query().path, 'manual.md');
  reload.surface.dispose();
  assert.equal(reload.listeners.size, 0);
  reload.browse('ignored');
  assert.equal(reload.query().dir, undefined);
});

test('surface boot: reopens this window choice, else the newest shared item or the server pointer, and yields to a live popout', async (t) => {
  const clock = createFakeTimers().install();
  t.after(() => clock.uninstall());
  const a = { id: 'a', rel: 'docs/a.md', name: 'a.md', rev: 1, updated_at: 9, ord: 1 };
  const b = { id: 'b', rel: 'abs:/srv/b.md', name: 'b.md', rev: 1, updated_at: 1, ord: 2 };
  async function boot({ remembered, list = [a, b], lastReply, peer = false } = {}) {
    const doc = createFakeDocument();
    const win = createFakeWindow({ document: doc });
    if (remembered !== undefined) win.sessionStorage.setItem('ws_pv_active', remembered);
    const calls = [];
    const api = surfaceApi(calls, { list, lastReply });
    const openFiles = createOpenFilesController({ api });
    const readingSync = createReadingSync({ api, watch: false, openFiles, timers: clock, now: () => clock.now });
    const { view, opened } = bootView(doc);
    const bus = createBus();
    if (peer) {
      const remote = bus.peer();
      remote.channel.addEventListener('message', (event) => {
        if (event.data.t === 'ping') remote.send({ t: 'here', rel: 'docs/a.md', name: 'a.md' });
      });
    }
    const surface = wireReadingSurface({
      document: doc, window: win, view, readingSync, openFiles, isDetachedSurface: false, timers: clock, now: () => clock.now,
      channelFactory: bus.factory,
    });
    t.after(() => { surface.dispose(); readingSync.close(); });
    const booting = surface.restoreLast();
    await drain();
    clock.advance(300);
    await drain();
    await booting;
    await drain();
    return { opened, calls, surface, view, bus };
  }
  assert.deepEqual((await boot({ remembered: 'b' })).opened, [['/srv/b.md', 'b.md']]);
  assert.deepEqual((await boot()).opened, [['docs/a.md', 'a.md']], 'a device that never chose follows the newest shared item');
  assert.deepEqual((await boot({ remembered: '' })).opened, [], 'a device that closed everything stays empty');
  const pointer = await boot({ list: [], lastReply: { rel: 'abs:/srv/x.pdf', name: 'x.pdf', pos: null, t: 0 } });
  assert.deepEqual(pointer.calls.filter(([path, body]) => path === '/api/read' && body?.last).map(([, body]) => body), [{ last: true }]);
  assert.deepEqual(pointer.opened, [['/srv/x.pdf', 'x.pdf']]);
  const popped = await boot({ remembered: 'b', peer: true });
  assert.deepEqual(popped.opened, [], 'a live popout keeps the preview there');
  assert.equal(popped.surface.popout.popped, true);
  assert.equal(findAll(popped.view.elements.previewBody, (n) => n.getAttribute?.('data-role') === 'popout-stub').length, 0,
    'main window must never render a popout-stub banner when preview is popped out');
  await popped.view.openAndReloadDocument('docs/c.md', 'c.md');
  await drain();
  assert.deepEqual(popped.opened, [], 'opens are routed to the popout while popped');
});

test('wireReadingSurface mounts follow toggle into followHost when provided and keeps previewHeader clean', async (t) => {
  const clock = createFakeTimers().install();
  t.after(() => clock.uninstall());
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const followHost = doc.register('pvstrip-follow-host');
  const existing = doc.createElement('div');
  followHost.appendChild(existing);
  const calls = [];
  const api = surfaceApi(calls, { list: [] });
  const openFiles = createOpenFilesController({ api });
  const readingSync = createReadingSync({ api, watch: false, openFiles, timers: clock, now: () => clock.now });
  const { view } = bootView(doc);
  const bus = createBus();
  const surface = wireReadingSurface({
    document: doc, window: win, view, readingSync, openFiles, followHost,
    isDetachedSurface: false, timers: clock, now: () => clock.now, channelFactory: bus.factory,
  });
  t.after(() => { surface.dispose(); readingSync.close(); });

  const inHeader = findAll(view.elements.previewHeader, (n) => n.getAttribute?.('data-action') === 'preview-follow');
  const inMenu = findAll(followHost, (n) => n.getAttribute?.('data-action') === 'preview-follow');
  assert.equal(inHeader.length, 0, 'follow button must not clutter previewHeader when followHost is provided');
  assert.equal(inMenu.length, 1);
  assert.equal(followHost.firstChild, inMenu[0], 'follow button prepends at top of followHost');
  assert.equal(inMenu[0].id, 'pvfollow');
  assert.equal(inMenu[0].textContent, '跟读：开');
  assert.equal(inMenu[0].classList.contains('is-active'), true);
  inMenu[0].click();
  assert.equal(inMenu[0].textContent, '跟读：关');
  assert.equal(inMenu[0].classList.contains('is-active'), false);
  surface.dispose();
  assert.equal(findAll(followHost, (n) => n.getAttribute?.('data-action') === 'preview-follow').length, 0);
});

test('wireReadingSurface renders compact dock icon before #pvhide, guards #filesshow, and preview.css covers hoisted popout #pvbar', async (t) => {
  const clock = createFakeTimers().install();
  t.after(() => clock.uninstall());
  const doc = createFakeDocument();
  const win = popWindow({ search: '?pop=1&host=h1', storage: createFakeStorage() });
  const { view } = bootView(doc);
  const hideBtn = doc.createElement('button');
  hideBtn.setAttribute('id', 'pvhide');
  view.elements.hidePreviewBtn = hideBtn;
  view.elements.previewHeader.appendChild(hideBtn);
  const api = surfaceApi([], { list: [] });
  const openFiles = createOpenFilesController({ api });
  const readingSync = createReadingSync({ api, watch: false, openFiles, timers: clock, now: () => clock.now });
  const bus = createBus();
  let showedFiles = 0;
  const surface = wireReadingSurface({
    document: doc, window: win, view, readingSync, openFiles,
    isDetachedSurface: true, timers: clock, now: () => clock.now, channelFactory: bus.factory,
    onShowFiles: () => { showedFiles += 1; },
  });
  t.after(() => { surface.dispose(); readingSync.close(); });

  const headerChildren = view.elements.previewHeader.children;
  const filesShow = doc.getElementById('filesshow');
  const dock = doc.getElementById('pvdock');
  assert.equal(headerChildren[0], filesShow, '#filesshow prepends at far left of previewHeader');
  assert.equal(filesShow.textContent, '▤');
  assert.equal(filesShow.getAttribute('title'), '展开文件栏');
  filesShow.click();
  assert.equal(showedFiles, 1);

  assert.ok(dock, '#pvdock mounts in popout mode');
  assert.equal(dock.classList.contains('ctl-sm'), true);
  assert.equal(dock.classList.contains('ws-icon-btn'), true);
  assert.equal(dock.getAttribute('title'), '移回主窗口');
  assert.ok(dock.children.some((n) => n.tagName === 'SVG'), '#pvdock renders the legacy dock SVG icon');
  assert.ok(headerChildren.indexOf(dock) < headerChildren.indexOf(hideBtn), '#pvdock sits before #pvhide');
  assert.equal(doc.getElementById('pvpop'), null);

  // Guard: when #filesshow already exists (mounted by files-preview-view), never duplicate it.
  const doc2 = createFakeDocument();
  const win2 = popWindow({ search: '?pop=1&host=h2', storage: createFakeStorage() });
  const { view: view2 } = bootView(doc2);
  const existingShow = doc2.createElement('button');
  existingShow.setAttribute('id', 'filesshow');
  view2.elements.previewHeader.appendChild(existingShow);
  const openFiles2 = createOpenFilesController({ api });
  const readingSync2 = createReadingSync({ api, watch: false, openFiles: openFiles2, timers: clock, now: () => clock.now });
  const surface2 = wireReadingSurface({
    document: doc2, window: win2, view: view2, readingSync: readingSync2, openFiles: openFiles2,
    isDetachedSurface: true, timers: clock, now: () => clock.now, channelFactory: bus.factory,
    onShowFiles: () => {},
  });
  t.after(() => { surface2.dispose(); readingSync2.close(); });
  assert.equal(findAll(view2.elements.previewHeader, (n) => n.id === 'filesshow').length, 1);

  const previewCss = readFileSync(new URL('../preview/preview.css', import.meta.url), 'utf8');
  assert.match(previewCss, /body\.pop\.pop-files-off[\s\S]*#filesshow\s*\{[^}]*display:\s*inline-flex/);
  assert.match(previewCss, /body\.pop\s+#pvbar::before/);
  assert.match(previewCss, /body\.pop\.pop-files-off\s+#pvbar::before\s*\{\s*display:\s*none;/);
  assert.match(previewCss, /\.ws-preview-bar\.is-zh\s+:is\(#pvcrop/);
  assert.match(previewCss, /body\.pop:has\(\[data-role="reading-hold"\]\)\s+#pvbar/);
  assert.match(previewCss, /\.ws-preview-bar\s+#pvlay\s*>\s*button:first-child\s*\{\s*border-radius:\s*var\(--ctl-r\)\s+0\s+0\s+var\(--ctl-r\)/);
  assert.match(previewCss, /\.ws-preview-bar\s+#pvlay\s*>\s*button:last-child\s*\{\s*border-radius:\s*0\s+var\(--ctl-r\)\s+var\(--ctl-r\)\s+0/);
});

test('markdown preview hooks block data:image/svg+xml and reading-frame rejects protocol-relative open messages', async () => {
  const { createMarkdownHooks } = await import('../preview/doc-view.js');
  const { createFrameChannel } = await import('../preview/reading-frame.js');
  const hooks = createMarkdownHooks('docs/readme.md');
  assert.equal(hooks.img('data:image/svg+xml,<svg onload=alert(1)>'), null);
  assert.equal(hooks.img('data:image/svg+xml;base64,PHN2Zz4='), null);
  assert.equal(hooks.img('data:image/png;base64,iVBORw0KGgo='), 'data:image/png;base64,iVBORw0KGgo=');

  const opened = [];
  const win = { postMessage() {} };
  const frame = { contentWindow: win, getAttribute: (name) => (name === 'data-generation' ? '1' : null) };
  let tNow = 1000;
  const channel = createFrameChannel({
    getFrame: () => frame,
    getDocumentRel: () => 'docs/page.html',
    onOpenLink: (target) => opened.push(target),
    now: () => (tNow += 5000),
  });
  channel.handleMessage({ source: win, origin: 'null', data: { ws: 'fh', t: 'ready', blocks: 1 } });
  channel.handleMessage({ source: win, origin: 'null', data: { ws: 'fh', t: 'open', rel: '//evil.invalid/a.html' } });
  channel.handleMessage({ source: win, origin: 'null', data: { ws: 'fh', t: 'open', rel: 'view-source:https://example.invalid' } });
  assert.deepEqual(opened, []);
  channel.handleMessage({ source: win, origin: 'null', data: { ws: 'fh', t: 'open', rel: 'other.md' } });
  assert.deepEqual(opened, ['docs/other.md']);
  channel.dispose();
});

test('reading: agent requests travel on the watch stream, and a reconnect asks for a missed one', async (t) => {
  const seen = [];
  let asked = 0;
  const h = readingHarness(t, { control: { onEvent: (event) => seen.push(event), catchUp: async () => { asked += 1; } } });
  h.emit('ui', { kind: 'ui', op: 'show', id: 'r1', rel: 'a.png', name: 'a.png', seq: 7 });
  await h.advance(0);
  assert.deepEqual(seen.map(({ op, id }) => [op, id]), [['show', 'r1']]);
  assert.equal(asked, 0);
  h.emit('resync', { kind: 'resync', seq: 8 });
  await h.advance(0);
  assert.equal(asked, 1);
});
