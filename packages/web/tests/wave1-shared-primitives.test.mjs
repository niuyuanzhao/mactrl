import assert from 'node:assert/strict';
import test from 'node:test';
import {
  createFakeDocument, createFakeEventSource, createFakeTimers, createFakeWebSocket, createFakeWindow, tick,
} from './helpers/fake-dom.mjs';
import {
  bindAnchoredPanel, cancelInlineConfirmation, confirmInline, placeWhenReady, reconcileKeyed,
} from '../shared/ui.js';
import { createDemandWatch, createWatchClient, formatWsUrl, observeSnapshot, WaiterRegistry } from '../shared/events.js';
import { mountFields } from '../shared/settings.js';
import { mountReorder } from '../shared/pointer-ui.js';
import { createDetachedLease } from '../shared/window-lease.js';

function browser() {
  const doc = createFakeDocument();
  const win = doc.defaultView = createFakeWindow({ document: doc });
  const mutations = new Set();
  win.MutationObserver = class {
    constructor(callback) { this.callback = callback; }
    observe() { mutations.add(this.callback); }
    disconnect() { mutations.delete(this.callback); }
  };
  const create = doc.createElement;
  doc.createElement = (tag) => {
    const node = create(tag);
    node.after = (sibling) => node.parentNode.insertBefore(sibling, node.nextSibling);
    const remove = node.removeChild;
    node.removeChild = (child) => {
      if (child.contains(doc.activeElement)) doc.activeElement = doc.body;
      return remove(child);
    };
    Object.defineProperty(node, 'selectedIndex', { get: () => node.children.findIndex((option) => option.value === node.value) });
    return node;
  };
  return { doc, win, mutations, flushMutations: () => { for (const notify of mutations) notify(); } };
}

const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};

const rect = (left, top, width, height) => ({ left, top, width, height, right: left + width, bottom: top + height });

test('keyed reconciliation retains a focused row, confirmation slot and scroll', async () => {
  const { doc } = browser();
  const host = doc.createElement('ul');
  doc.body.append(host);
  const removed = [];
  const specs = {
    key: (x) => x.id,
    create() {
      const row = doc.createElement('li');
      row.append(doc.createElement('button'));
      return row;
    },
    patch: (row, entry) => { row.firstChild.textContent = entry.text; },
    remove: (row, entry) => { removed.push([row, entry.id]); },
  };
  const a = { id: 'a', text: 'alpha' }, b = { id: 'b', text: 'beta' }, c = { id: 'c', text: 'gamma' };
  reconcileKeyed(host, [a, b, c], specs);
  const [rowA, rowB, rowC] = [...host.children];
  const choice = confirmInline(rowA, { anchor: rowA.firstChild, message: 'Remove?' });
  const slot = rowA.children[1];
  const focus = doc.activeElement;
  host.scrollLeft = 18;
  host.scrollTop = 52;
  const ownership = reconcileKeyed(host, [c, b, { ...a, text: 'updated' }], specs);
  assert.deepEqual(host.children, [rowC, rowB, rowA]);
  assert.equal(rowA.children[1], slot);
  assert.equal(doc.activeElement, focus);
  assert.equal(focus.focused, 1, 'the native focus was not lost and reacquired');
  assert.deepEqual([host.scrollLeft, host.scrollTop], [18, 52]);
  assert.equal(rowA.firstChild.textContent, 'updated');
  assert.throws(() => reconcileKeyed(host, [b, b], specs), /unique/);
  assert.deepEqual(host.children, [rowC, rowB, rowA]);
  slot.firstChild.nextSibling.click();
  assert.equal(await choice, true);
  ownership.dispose();
  ownership.dispose();
  assert.deepEqual(removed, [[rowC, 'c'], [rowB, 'b'], [rowA, 'a']]);
  assert.equal(host.children.length, 0);
});

test('confirmation declines exactly once on supersede, Escape, explicit disposal or detachment', async () => {
  const { doc, win, mutations, flushMutations } = browser();
  const owner = doc.createElement('section');
  const anchor = doc.createElement('button');
  owner.append(anchor);
  doc.body.append(owner);
  anchor.focus();
  const ask = () => confirmInline(owner, { anchor, message: 'Continue?', detail: 'Irreversible', variant: 'danger' });
  const first = ask();
  const retiredYes = owner.children[1].children[2];
  const second = ask();
  retiredYes.click();
  assert.equal(await first, false);
  const dialog = owner.children[1];
  assert.equal(dialog.getAttribute('role'), 'alertdialog');
  assert.equal(dialog.getAttribute('aria-describedby'), dialog.children[1].id);
  const escape = doc.dispatch('keydown', { key: 'Escape', target: doc.activeElement,
    stopImmediatePropagation() { this.stopped = true; } });
  assert.equal(escape.defaultPrevented, true);
  assert.equal(await second, false);
  assert.equal(doc.activeElement, anchor);
  const third = ask();
  cancelInlineConfirmation(owner);
  assert.equal(await third, false);
  const fourth = ask();
  owner.remove();
  flushMutations();
  assert.equal(await fourth, false);
  assert.equal(await ask(), false);
  assert.equal(mutations.size, 0);
  assert.equal(doc.listenerCount('keydown'), 0);
  assert.equal(win.listenerCount('pagehide'), 0);
});

test('anchored panel clamps, follows the trigger and distinguishes Escape from outside dismissal', () => {
  const { doc, win } = browser();
  const trigger = doc.createElement('button'), panel = doc.createElement('div'), outside = doc.createElement('input');
  doc.body.append(trigger, panel, outside);
  trigger.getBoundingClientRect = () => rect(280, 185, 18, 10);
  panel.getBoundingClientRect = () => rect(0, 0, 100, 50);
  win.innerWidth = 300;
  win.innerHeight = 200;
  const reasons = [];
  const binding = bindAnchoredPanel({ trigger, panel, onShow: () => panel.focus(), onHide: (reason) => reasons.push(reason) });
  trigger.click();
  assert.equal(trigger.getAttribute('aria-expanded'), 'true');
  assert.deepEqual([panel.style.left, panel.style.top], ['192px', '131px']);
  assert.equal(doc.activeElement, panel);
  trigger.getBoundingClientRect = () => rect(18, 20, 18, 10);
  doc.dispatch('scroll');
  assert.deepEqual([panel.style.left, panel.style.top], ['18px', '34px']);
  doc.dispatch('keydown', { key: 'Escape' });
  assert.equal(doc.activeElement, trigger);
  binding.show();
  outside.focus();
  doc.dispatch('pointerdown', { target: outside });
  assert.equal(doc.activeElement, outside);
  assert.deepEqual(reasons, ['escape', 'outside']);
  binding.dispose();
  trigger.click();
  assert.equal(panel.hidden, true);
  assert.equal(doc.listenerCount(), 0);
  assert.equal(win.listenerCount(), 0);
});

test('placement cancel settles an in-flight promise and releases readiness, RAF and deadline', async () => {
  const clock = createFakeTimers().install();
  try {
    const read = deferred();
    let context, ready;
    let removed = 0;
    let placed = 0;
    const attempt = placeWhenReady({
      observeReady: (wake) => { ready = wake; return () => removed++; },
      place: (ctx) => { context = ctx; placed++; return read.promise; },
      settle: () => assert.fail('canceled placement must not settle a late result'),
      fallbackMs: 100,
    });
    clock.advance(16);
    assert.equal(placed, 1);
    ready();
    attempt.cancel();
    assert.equal(await attempt, false);
    assert.equal(context.signal.aborted, true);
    assert.equal(removed, 1);
    assert.equal(clock.pendingCount, 0);
    read.resolve(true);
    await tick();
    assert.equal(clock.pendingCount, 0);
  } finally { clock.uninstall(); }
});

test('placement observes size readiness and bounds a never-ready host', async () => {
  const { doc, win } = browser();
  const clock = createFakeTimers().install();
  try {
    const target = doc.createElement('div');
    let resized;
    let cleaned = 0;
    win.ResizeObserver = class {
      constructor(fn) { resized = fn; }
      observe(node) { assert.equal(node, target); }
      disconnect() { cleaned++; }
    };
    win.setTimeout = clock.setTimeout;
    win.clearTimeout = clock.clearTimeout;
    let ready = false;
    const settling = [];
    const result = placeWhenReady({ observeReady: target, place: () => ready && 'anchor',
      settle: (value) => settling.push(value), fallbackMs: 100 });
    clock.advance(0);
    await tick();
    ready = true;
    resized();
    clock.advance(0);
    assert.equal(await result, 'anchor');
    assert.deepEqual(settling, ['anchor']);
    assert.equal(cleaned, 1);
    const missing = placeWhenReady({ place: () => false, fallbackMs: 50 });
    clock.advance(50);
    assert.equal(await missing, false);
    assert.equal(clock.pendingCount, 0);
  } finally { clock.uninstall(); }
});

test('placement cadence uses the injected receiver and keeps trying without a deadline', async () => {
  const timers = createFakeTimers();
  const clock = {
    setTimeout(fn, ms) { assert.equal(this, clock); return timers.setTimeout(fn, ms); },
    clearTimeout(id) { assert.equal(this, clock); timers.clearTimeout(id); },
  };
  let attempts = 0;
  const pending = placeWhenReady({ clock, pollMs: 650, fallbackMs: null,
    place: () => ++attempts === 3 && 'anchor' });
  for (let n = 0; n < 3; n++) {
    timers.advance(649);
    assert.equal(attempts, n);
    timers.advance(1);
    await tick();
  }
  assert.equal(await pending, 'anchor');
  assert.equal(timers.pendingCount, 0);
});

test('joined snapshot reads coalesce without rushing the first sample or renewing before settlement', async () => {
  const timers = createFakeTimers();
  const clock = {
    setTimeout(fn, ms) { assert.equal(this, clock); return timers.setTimeout(fn, ms); },
    clearTimeout(id) { assert.equal(this, clock); timers.clearTimeout(id); },
  };
  const reads = [], applied = [];
  const observer = observeSnapshot({ firstMs: 10, intervalMs: () => 15, timers: clock,
    read: ({ signal }) => { const work = deferred(); reads.push({ ...work, signal }); return work.promise; },
    accept: (value) => applied.push(value),
  });
  const first = observer.wake({ join: true });
  timers.advance(9);
  assert.equal(observer.wake({ join: true }), first);
  assert.equal(reads.length, 0);
  timers.advance(1);
  assert.equal(observer.wake({ join: true }), first);
  timers.advance(100);
  assert.equal(reads.length, 1);
  reads[0].resolve('current');
  assert.equal(await first, 'current');
  timers.advance(14);
  assert.equal(reads.length, 1);
  timers.advance(1);
  const retired = observer.wake({ join: true });
  observer.invalidate();
  const newer = observer.wake({ join: true });
  assert.equal(observer.wake({ join: true }), newer);
  assert.equal(reads[1].signal.aborted, true);
  reads[1].resolve('retired');
  assert.equal(await retired, null);
  reads[2].resolve('fresh');
  assert.equal(await newer, 'fresh');
  assert.deepEqual(applied, ['current', 'fresh']);
  observer.dispose();
  assert.equal(timers.pendingCount, 0);
});

test('snapshot observer aborts/fences a pre-ACK GET, coalesces wakes and leaves no hidden poll', async () => {
  const timers = createFakeTimers();
  const reads = [], accepted = [];
  let want = false;
  const observer = observeSnapshot({
    want: () => want, intervalMs: 25, timers,
    read: ({ signal, epoch }) => {
      const read = { ...deferred(), signal, epoch };
      reads.push(read);
      return read.promise; // Deliberately ignores abort.
    },
    accept: (snapshot) => accepted.push(snapshot),
  });
  observer.wake();
  assert.equal(reads.length, 0);
  assert.equal(timers.pendingCount, 0);
  want = true;
  observer.wake();
  observer.invalidate();
  accepted.push('external ACK');
  observer.wake();
  observer.wake();
  assert.equal(reads[0].signal.aborted, true);
  assert.equal(reads.length, 1, 'the aborted read still owns the flight until it settles');
  reads[0].resolve('old');
  await tick();
  assert.equal(reads.length, 2);
  assert.ok(reads[1].epoch > reads[0].epoch);
  assert.deepEqual(accepted, ['external ACK']);
  reads[1].resolve('new');
  await tick();
  assert.deepEqual(accepted, ['external ACK', 'new']);
  assert.equal(timers.pendingCount, 1);
  want = false;
  timers.advance(25);
  assert.equal(reads.length, 2);
  assert.equal(timers.pendingCount, 0);
  want = true;
  observer.wake();
  observer.suspend();
  reads[2].resolve('hidden');
  await tick();
  assert.deepEqual(accepted, ['external ACK', 'new']);
  observer.dispose();
  observer.wake();
  assert.equal(reads.length, 3);
});

function watchFixture() {
  const sockets = [], sources = [], statuses = [], events = [], resyncs = [];
  const timers = createFakeTimers();
  const watch = createDemandWatch({
    open({ onEvent, onStatus, initialCursor }) {
      const socket = createFakeWebSocket('/watch');
      socket.onmessage = (event) => onEvent(JSON.parse(event.data));
      socket.onopen = () => onStatus('open');
      socket.onclose = (event) => onStatus('closed', event);
      sockets.push({ socket, initialCursor });
      return socket;
    },
    fallback: (callbacks) => createWatchClient({ ...callbacks, url: '/events', eventSourceFactory(url) {
      const source = createFakeEventSource(url);
      sources.push(source);
      return source;
    } }),
    onStatus: (status) => statuses.push(status), onEvent: (event) => events.push(event),
    onResync: (event, reason) => resyncs.push([event, reason]), reconnect: { timers, delayMs: 10 },
  });
  return { watch, sockets, sources, statuses, events, resyncs, timers };
}

test('WS pre-delivery fallback preserves native transient SSE resume; only terminal close rebuilds with cursor', () => {
  const { watch, sockets, sources, statuses, events, resyncs, timers } = watchFixture();
  watch.start();
  const ws = sockets[0].socket;
  ws.open(); // Transport open alone is not delivery.
  ws.serverClose();
  assert.equal(sources.length, 1);
  ws.receive('{"seq":99,"stale":true}');
  assert.deepEqual(events, []);
  const source = sources[0];
  source.emit('message', { data: '{"text":"fresh"}', lastEventId: '4' });
  source.readyState = 0;
  source.emit('error');
  assert.equal(statuses.at(-1), 'reconnecting');
  assert.equal(source.closed, false);
  assert.equal(timers.pendingCount, 0);
  timers.advance(30);
  assert.equal(sources.length, 1);
  source.emit('open');
  source.emit('watch_sync', { data: '{"seq":2}', lastEventId: '2' });
  assert.deepEqual(resyncs, [[{ seq: 2 }, 'watch_sync']]);
  source.readyState = 2;
  source.emit('error');
  assert.equal(timers.pendingCount, 1);
  timers.advance(10);
  assert.equal(sources[1].url, '/events?after=2');
  assert.deepEqual(events, [{ text: 'fresh' }]);
  watch.dispose();
  assert.equal(sources[1].closed, true);
});

test('WS delivery prohibits fallback on subsequent attempts and fences retired frames with one retry', () => {
  const { watch, sockets, sources, events, timers } = watchFixture();
  watch.start();
  const first = sockets[0].socket;
  first.receive('{"seq":7}');
  first.serverClose();
  first.serverClose();
  first.receive('{"seq":90}');
  assert.equal(timers.pendingCount, 1);
  timers.advance(10);
  assert.equal(sockets[1].initialCursor, 7);
  first.receive('{"seq":91}');
  sockets[1].socket.serverClose();
  assert.equal(sources.length, 0);
  assert.deepEqual(events, [{ seq: 7 }]);
  watch.stop();
  timers.advance(30);
  assert.equal(sockets.length, 2);
});

test('4401 is terminal even before delivery: no fallback, retry or revival by stale frames', () => {
  const { watch, sockets, sources, statuses, events, timers } = watchFixture();
  const stop = watch.subscribe(() => assert.fail('latched stream delivered a stale frame'));
  sockets[0].socket.serverClose(4401);
  sockets[0].socket.receive('{"seq":4}');
  stop();
  watch.start();
  watch.kick();
  timers.advance(30);
  assert.equal(watch.authLatched, true);
  assert.equal(statuses.at(-1), 'auth-expired');
  assert.equal(sources.length, 0);
  assert.equal(sockets.length, 1);
  assert.deepEqual(events, []);
});

test('subscriber hub keeps one connection until the final demand leaves', () => {
  const { watch, sockets } = watchFixture();
  const a = [], b = [];
  const offA = watch.subscribe((event) => a.push(event.seq));
  const offB = watch.subscribe((event) => b.push(event.seq));
  assert.equal(sockets.length, 1);
  const [{ socket }] = sockets;
  socket.receive('{"seq":1}');
  offA();
  assert.equal(socket.closed, false);
  socket.receive('{"seq":2}');
  offB();
  assert.equal(socket.closed, true);
  socket.receive('{"seq":3}');
  assert.deepEqual(a, [1]);
  assert.deepEqual(b, [1, 2]);
});

test('same-origin socket URLs preserve paths/queries and reject authority or scheme changes', () => {
  assert.equal(formatWsUrl('/ws?mode=1#ignore', { protocol: 'https:', host: '[::1]:443' }), 'wss://[::1]/ws?mode=1');
  assert.equal(formatWsUrl('watch', { href: 'http://example.test:80/area/page' }), 'ws://example.test/area/watch');
  assert.equal(formatWsUrl('wss://example.test/ws', { origin: 'https://example.test' }), 'wss://example.test/ws');
  for (const path of ['//other.test/ws', 'ws://example.test/ws', 'blob:https://example.test/ws', 'https://x@example.test/ws']) {
    assert.throws(() => formatWsUrl(path, { origin: 'https://example.test' }), /same-origin/);
  }
});

test('ack waiter arms before synchronous send; cancel/timeout/failure settle only their own waits', async () => {
  const timers = createFakeTimers();
  const registry = new WaiterRegistry({ timers });
  const other = registry.wait((message) => message.id === 'other', 100);
  const ack = registry.sendAndWait('ack', (id) => registry.resolve({ id, placed: true }));
  assert.deepEqual(await ack, { id: 'ack', placed: true });
  const expired = [];
  const cancel = registry.sendAndWait('cancel', () => {}, { timeoutMs: 10, onTimeout: (id) => expired.push(id) });
  const slow = registry.sendAndWait('slow', () => {}, { timeoutMs: 10, onTimeout: (id) => expired.push(id) });
  assert.equal(cancel.cancel(), true);
  assert.equal(cancel.cancel(), false);
  assert.equal(await cancel, null);
  timers.advance(10);
  assert.equal(await slow, null);
  assert.deepEqual(expired, ['slow']);
  await assert.rejects(registry.sendAndWait('failed', async () => { throw new Error('send failed'); }), /send failed/);
  assert.equal(timers.pendingCount, 1);
  registry.clear();
  assert.equal(await other, null);
  assert.equal(timers.pendingCount, 0);
});

test('field mounts update typed drafts, retain invalid raw JSON and do not overwrite the active editor', () => {
  const { doc } = browser();
  const host = doc.createElement('div');
  doc.body.append(host);
  const draft = { name: 'saved', count: 2, live: false, route: 'unavailable', extra: { before: 1 } };
  const changes = [];
  const fields = mountFields(host, {
    name: { type: 'text' }, count: { type: 'number' }, live: { type: 'toggle' },
    route: { type: 'select', values: ['a', 'b'] }, extra: { type: 'json' },
  }, draft, (key, result) => changes.push([key, result.valid]));
  const [name, count, live, route, extra] = host.children.map((label) => label.lastChild);
  assert.equal(route.lastChild.textContent, 'unavailable');
  name.focus();
  name.value = 'in-progress';
  draft.count = 3;
  fields.refresh();
  assert.equal(name.value, 'in-progress');
  assert.equal(count.value, '3');
  name.dispatch('input');
  count.value = '4.5';
  count.dispatch('input');
  live.checked = true;
  live.dispatch('change');
  route.value = '1';
  route.dispatch('change');
  extra.value = '{';
  extra.dispatch('input');
  fields.refresh();
  assert.equal(extra.value, '{');
  assert.equal(extra.getAttribute('aria-invalid'), 'true');
  assert.deepEqual(draft, { name: 'in-progress', count: 4.5, live: true, route: 'b', extra: { before: 1 } });
  extra.value = '{"after":2}';
  extra.dispatch('input');
  assert.deepEqual(draft.extra, { after: 2 });
  assert.deepEqual(changes, [['name', true], ['count', true], ['live', true], ['route', true], ['extra', false], ['extra', true]]);
  fields.dispose();
  assert.equal(host.children.length, 0);
  assert.equal(extra.listenerCount(), 0);
});

function reorderFixture(axis) {
  const { doc, win } = browser();
  const container = doc.createElement('div');
  const commits = [], previews = [], cancellations = [], captures = [];
  doc.body.append(container);
  const render = (keys) => {
    const rows = keys.map((key, index) => {
      const row = doc.createElement('div');
      const grip = doc.createElement('button');
      row.dataset.key = key;
      grip.className = 'grip';
      row.append(grip);
      row.getBoundingClientRect = () => rect(index * 40, index * 40, 30, 30);
      return row;
    });
    container.replaceChildren(...rows);
  };
  render(['a', 'b', 'c']);
  container.setPointerCapture = (id) => captures.push(['take', id]);
  container.releasePointerCapture = (id) => captures.push(['release', id]);
  const ids = (rows) => [...rows].map((row) => row.dataset.key);
  const binding = mountReorder({ axis, container, items: () => container.children, handleSelector: '.grip',
    focusKey: (row) => row.dataset.key,
    onPreview(order) { previews.push(ids(order)); if (axis === 'horizontal') render(ids(order)); },
    onCommit(order) { commits.push(ids(order)); render(ids(order)); },
    onCancel(order) { cancellations.push(ids(order)); render(ids(order)); },
  });
  const pointer = (target, at, pointerId = 1) => ({ target, pointerId, clientX: at, clientY: at });
  return { doc, win, container, binding, commits, previews, cancellations, captures, pointer, ids };
}

test('vertical reorder ignores small travel and foreign pointers, commits on release and restores on cancel', () => {
  const { win, container, binding, commits, previews, cancellations, captures, pointer, ids } = reorderFixture('vertical');
  const grip = container.firstChild.firstChild;
  container.dispatch('pointerdown', pointer(grip, 15));
  win.dispatch('pointermove', pointer(grip, 18));
  win.dispatch('pointermove', pointer(grip, 120, 2));
  assert.deepEqual(previews, []);
  win.dispatch('pointermove', pointer(grip, 120));
  assert.deepEqual(previews, [['b', 'c', 'a']]);
  assert.deepEqual(commits, []);
  win.dispatch('pointercancel', pointer(grip, 120));
  assert.deepEqual(cancellations, [['a', 'b', 'c']]);
  assert.deepEqual(ids(container.children), ['a', 'b', 'c']);
  container.dispatch('pointerdown', pointer(container.firstChild.firstChild, 15, 3));
  win.dispatch('pointerup', pointer(container, 120, 3));
  assert.deepEqual(commits, [['b', 'c', 'a']]);
  assert.deepEqual(captures, [['take', 1], ['release', 1], ['take', 3], ['release', 3]]);
  binding.dispose();
  assert.equal(win.listenerCount(), 0);
});

test('horizontal live preview restores original order on lost capture; keyboard retains rebuilt focus and bounds', () => {
  const { doc, win, container, binding, commits, previews, cancellations, pointer } = reorderFixture('horizontal');
  const grip = container.firstChild.firstChild;
  grip.focus();
  container.dispatch('pointerdown', pointer(grip, 15));
  win.dispatch('pointermove', pointer(grip, 60));
  assert.deepEqual(previews, [['b', 'a', 'c']]);
  container.dispatch('lostpointercapture', pointer(container, 60));
  assert.deepEqual(cancellations, [['a', 'b', 'c']]);
  assert.deepEqual(commits, []);
  const key = (arrow) => container.dispatch('keydown', { key: arrow, target: doc.activeElement });
  key('ArrowLeft');
  assert.deepEqual(commits, []);
  key('ArrowRight');
  assert.deepEqual(commits, [['b', 'a', 'c']]);
  assert.equal(doc.activeElement.parentNode.dataset.key, 'a');
  binding.dispose();
  assert.equal(container.listenerCount(), 0);
});

test('a detached lease uses external transport without closing it and fences obsolete replies', async () => {
  const { win } = browser();
  const sent = [], handlers = new Set();
  let reply, closed = 0;
  const handover = deferred();
  const transport = {
    postMessage: (message) => sent.push(message),
    subscribe: (handler) => { handlers.add(handler); return () => handlers.delete(handler); },
    close: () => assert.fail('externally owned transport must not close'),
  };
  let serial = 0;
  win.crypto = { randomUUID: () => `id-${++serial}` };
  const lease = createDetachedLease({ window: win, kind: 'explain', transport,
    onAsk: (_message, send) => { reply = send; }, onRetire: () => handover.promise,
    acceptPull: ({ request_id }) => request_id === 'valid', closeWindow: () => closed++,
  });
  const publish = (data) => { for (const handler of handlers) handler({ data }); };
  const stop = lease.start();
  const [{ claim, at }] = sent;
  assert.equal(sent[0].type, 'claim');
  assert.equal(lease.start(), stop);
  publish({ type: 'pull', kind: 'explain', claim, request_id: 'expired' });
  publish({ type: 'claim', kind: 'explain', claim: 'older', at: at - 1 });
  assert.equal(lease.retiring, false);
  publish({ type: 'explain-ask', kind: 'explain', claim });
  win.dispatch('pagehide');
  assert.equal(sent.at(-1).why, 'unload');
  win.dispatch('pageshow', { persisted: true });
  assert.notEqual(sent.at(-1).claim, claim);
  const newClaim = sent.at(-1).claim;
  reply({ type: 'explain-ack' });
  assert.equal(sent.at(-1).type, 'claim');
  publish({ type: 'pull', kind: 'explain', claim, request_id: 'valid' });
  assert.equal(lease.retiring, false);
  publish({ type: 'pull', kind: 'explain', claim: newClaim, request_id: 'valid' });
  assert.equal(lease.retiring, true);
  handover.resolve();
  await tick();
  assert.equal(closed, 1);
  assert.equal(sent.at(-1).why, 'retired');
  assert.equal(lease.retired, true);
  stop();
  assert.equal(handlers.size, 0);
  assert.equal(win.listenerCount(), 0);
});
