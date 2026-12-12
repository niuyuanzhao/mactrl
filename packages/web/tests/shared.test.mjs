import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { classifyApiResult, createApiClient, KeyedWriteQueue } from '../shared/api.js';
import { createChannelBridge, createWatchClient, WaiterRegistry } from '../shared/events.js';
import { createSettingsController, validateField, validateForm } from '../shared/settings.js';
import { createPreparedTransaction, createStripMenuController } from '../shared/ui.js';

const tick = () => new Promise((resolve) => setImmediate(resolve));
const json = (status, body) => new Response(JSON.stringify(body), { status });

test('control tiers and the combined alert surface reference the shared tokens', async () => {
  const css = await readFile(new URL('../shared/tokens.css', import.meta.url), 'utf8');
  for (const [tier, height, radius] of [['xs', 20, 5], ['sm', 26, 6], ['md', 32, 7], ['lg', 44, 10]]) {
    assert.match(css, new RegExp(`--ctl-${tier}-h: ${height}px;`));
    assert.match(css, new RegExp(`--ctl-${tier}-r: ${radius}px;`));
    const rule = css.match(new RegExp(`\\.ctl-${tier}\\s*\\{([^}]+)\\}`))?.[1];
    assert.match(rule, new RegExp(`--ctl-h: var\\(--ctl-${tier}-h\\);`));
    assert.match(rule, new RegExp(`--ctl-r: var\\(--ctl-${tier}-r\\);`));
  }
  const combined = css.match(/\.is-active\.is-alert\s*\{([^}]+)\}/)?.[1];
  assert.match(combined, /background-color: var\(--status-alert-bg\);/);
  assert.match(combined, /outline: 2px solid var\(--status-active-accent\);/);
});

test('queue serializes staged writes, overlaps keys, and drains newly enqueued work', async () => {
  const queue = new KeyedWriteQueue();
  const stage1 = Promise.withResolvers();
  const stage2 = Promise.withResolvers();
  const late = Promise.withResolvers();
  const events = [];
  const one = queue.enqueue('page-a', async () => {
    events.push('stage 1 start');
    await stage1.promise;
    events.push('stage 1 finish');
  });
  const two = queue.enqueue('page-a', async () => {
    events.push('stage 2 start');
    await stage2.promise;
    events.push('stage 2 finish');
    queue.enqueue('page-c', () => late.promise);
  });
  const other = queue.enqueue('page-b', () => events.push('page b finish'));
  assert.equal(queue.pendingCount('page-a'), 2);
  assert.equal(queue.pendingCount(), 3);
  let drained = false;
  const drain = queue.drain().then(() => { drained = true; });
  await queue.drain('page-b');
  await other;
  assert.deepEqual(events, ['stage 1 start', 'page b finish']);
  assert.equal(drained, false);
  stage1.resolve();
  await one;
  await tick();
  assert.deepEqual(events.slice(-2), ['stage 1 finish', 'stage 2 start']);
  assert.equal(queue.pendingCount(), 1);
  stage2.resolve();
  await two;
  await tick();
  assert.equal(drained, false);
  late.resolve();
  await drain;
  assert.equal(queue.pendingCount(), 0);
});

test('a rejected write propagates to its caller and does not poison its lane', async () => {
  const queue = new KeyedWriteQueue();
  const failure = new Error('Write failed');
  const rejected = queue.enqueue('page', () => { throw failure; });
  const next = queue.enqueue('page', () => 'written');
  await assert.rejects(rejected, (error) => error === failure);
  assert.equal(await next, 'written');
  await queue.drain('page');
  assert.equal(queue.pendingCount('page'), 0);
});

test('API classifies status and body and notifies auth only once per client', async () => {
  const cases = [[200, 'ok'], [401, 'auth'], [401, 'auth'], [409, 'conflict'], [400, 'validation'],
    [422, 'validation'], [403, 'http'], [500, 'http'], [0, 'network']];
  const responses = cases.map(([status]) => status ? json(status, { rev: 7 }) : null);
  const auth = [];
  const api = createApiClient({
    fetchImpl: async () => {
      const response = responses.shift();
      if (!response) throw new TypeError('Offline');
      return response;
    },
    onAuthRequired: (result) => auth.push(result),
  });
  for (const [status, kind] of cases) {
    const result = await api.getJson('/api/settings');
    assert.deepEqual(result, classifyApiResult(status ? { status } : null, status ? { rev: 7 } : null));
    assert.equal(result.ok, kind === 'ok');
    assert.equal(result.kind, kind);
  }
  assert.equal(auth.length, 1);
  assert.equal(auth[0].status, 401);
  assert.equal(classifyApiResult({ status: 409 }, { error: 'Stale revision' }).error, 'Stale revision');
});

test('API decodes absent and malformed JSON safely and merges request headers', async () => {
  const responses = [new Response(null, { status: 204 }), new Response('<html>', { status: 500 })];
  const api = createApiClient({
    defaultHeaders: { 'X-App': 'default', 'X-Client': 'web' },
    fetchImpl: async (path, init) => {
      assert.equal(path, '/api/items');
      assert.equal(init.headers.get('X-App'), 'override');
      assert.equal(init.headers.get('X-Client'), 'web');
      assert.equal(init.headers.get('Accept'), 'application/json');
      assert.equal(init.method, 'GET');
      return responses.shift();
    },
  });
  const options = { headers: { 'x-app': 'override' }, method: 'POST' };
  assert.deepEqual(await api.getJson('/api/items', options), { ok: true, kind: 'ok', status: 204, data: null, error: null });
  assert.deepEqual(await api.getJson('/api/items', options), { ok: false, kind: 'http', status: 500, data: null, error: 'HTTP 500.' });
});

test('API never retries POST and rejects unencodable payloads before sending', async () => {
  const posts = [];
  const api = createApiClient({ fetchImpl: async (path, init) => {
    posts.push({ path, method: init.method, contentType: init.headers.get('Content-Type'), body: init.body });
    throw new TypeError('Connection lost after send');
  } });
  assert.equal((await api.postJson('/api/settings', { enabled: true })).kind, 'network');
  assert.deepEqual(posts, [{ path: '/api/settings', method: 'POST', contentType: 'application/json', body: '{"enabled":true}' }]);
  const circular = {};
  circular.self = circular;
  assert.equal((await api.postJson('/api/settings', circular)).kind, 'validation');
  assert.equal(posts.length, 1);
});

test('request deadlines cover decode and an external abort stops or prevents fetch', async () => {
  const abort = new AbortController();
  let fetches = 0;
  let supplied;
  const api = createApiClient({ fetchImpl: async (_, { signal }) => {
    fetches++;
    supplied = signal;
    return { status: 200, json: () => new Promise((_, reject) => signal.addEventListener('abort', () => setImmediate(() => reject(new Error('Late abort'))), { once: true })) };
  } });
  const timed = await api.requestJson('/api/items', { timeoutMs: 5 });
  assert.equal(timed.kind, 'network');
  assert.equal(timed.error, 'Request timed out.');
  assert.equal(supplied.aborted, true);
  const pending = api.getJson('/api/items', { signal: abort.signal });
  abort.abort();
  assert.equal((await pending).error, 'Request aborted.');
  assert.equal(supplied.aborted, true);
  assert.equal((await api.getJson('/api/items', { signal: abort.signal })).kind, 'network');
  assert.equal(fetches, 2);
});

test('waiters are consumed once in FIFO order within one registry only', async () => {
  const one = new WaiterRegistry();
  const two = new WaiterRegistry();
  const matches = (msg) => msg.type === 'ready';
  const first = one.wait(matches);
  const second = one.wait(matches);
  const isolated = two.wait(matches);
  const message = { type: 'ready' };
  assert.equal(one.resolve({ type: 'other' }), false);
  assert.equal(one.resolve(message), true);
  assert.equal(await first, message);
  const another = { type: 'ready', n: 2 };
  assert.equal(one.resolve(another), true);
  assert.equal(one.resolve(message), false);
  assert.equal(await second, another);
  two.clear();
  assert.equal(await isolated, null);
});

test('waiter timeout and clear remove predicates and permit reuse', async () => {
  const registry = new WaiterRegistry();
  let checked = 0;
  assert.equal(await registry.wait(() => { checked++; return true; }, 2), null);
  assert.equal(registry.resolve('late'), false);
  assert.equal(checked, 0);
  const pending = registry.wait(() => true);
  registry.clear();
  assert.equal(registry.resolve('cleared'), false);
  assert.equal(await pending, null);
  const fresh = registry.wait(() => true);
  assert.equal(registry.resolve(0), true);
  assert.equal(await fresh, 0);
});

class FakeSource extends EventTarget {
  readyState = 0;
  closes = 0;
  close() { this.closes++; this.readyState = 2; }
  emit(type, data, lastEventId) {
    const event = new Event(type);
    Object.assign(event, { data, lastEventId });
    this.dispatchEvent(event);
  }
}

test('watch keeps a native source through transient errors and resumes explicitly with the cursor', () => {
  const sources = [];
  const events = [];
  const statuses = [];
  const watch = createWatchClient({
    url: '/api/read/watch?view=main&after=99#anchor', initialCursor: 3,
    eventSourceFactory: (url) => {
      const source = new FakeSource();
      sources.push({ source, url });
      return source;
    },
    onEvent: (data) => events.push(data), onStatus: (status) => statuses.push(status),
  });
  const [{ source, url }] = sources;
  assert.equal(url, '/api/read/watch?view=main&after=3#anchor');
  source.emit('open');
  source.emit('message', '{"kind":"pos","seq":4}');
  source.emit('error');
  assert.equal(source.closes, 0);
  assert.equal(sources.length, 1);
  source.emit('open');
  source.emit('message', '{"kind":"pos"}', '5');
  source.emit('message', '{"kind":"pos","seq":3}');
  assert.equal(watch.lastSeq, 5);
  assert.deepEqual(events[0], { kind: 'pos', seq: 4 });
  assert.deepEqual(statuses, ['connecting', 'open', 'reconnecting', 'open']);
  watch.reconnectWithCursor();
  assert.equal(source.closes, 1);
  assert.equal(sources[1].url, '/api/read/watch?view=main&after=5#anchor');
  source.emit('message', '{"seq":100}');
  assert.equal(watch.lastSeq, 5);
  assert.equal(events.length, 3);
  watch.close();
  watch.close();
  assert.equal(sources[1].source.closes, 1);
});

test('watch forwards every authoritative resync, handles restart, and reports malformed input', () => {
  const source = new FakeSource();
  const resyncs = [];
  const statuses = [];
  const watch = createWatchClient({
    url: '/watch', initialCursor: 12, eventSourceFactory: () => source,
    onEvent: () => assert.fail('Control frame reached onEvent'),
    onResync: (data, reason) => resyncs.push([reason, data]),
    onStatus: (status) => statuses.push(status),
  });
  source.emit('message', '{"kind":"resync","seq":0}', '0');
  const sync = { type: 'explain_stream_refresh', reason: 'watch_sync' };
  source.emit('message', JSON.stringify(sync));
  source.emit('message', JSON.stringify(sync));
  source.emit('resync', '{"seq":1}');
  source.emit('watch_sync', '{}');
  source.emit('message', '[1]');
  assert.deepEqual(resyncs, [['resync', { kind: 'resync', seq: 0 }], ['watch_sync', sync],
    ['watch_sync', sync], ['resync', { seq: 1 }], ['watch_sync', {}]]);
  assert.equal(watch.lastSeq, 1);
  assert.equal(statuses.at(-1), 'invalid-message');
  watch.close();
});

function fakeChannels() {
  const peers = new Set();
  const sent = [];
  const origin = 'https://example.test';
  function channelFactory() {
    const peer = new EventTarget();
    peer.close = () => peers.delete(peer);
    peer.postMessage = (data) => {
      sent.push(structuredClone(data));
      for (const other of peers) {
        if (other !== peer) other.dispatchEvent(new MessageEvent('message', { data: structuredClone(data), origin }));
      }
    };
    peers.add(peer);
    return peer;
  }
  function inject(data, fromOrigin = origin) {
    for (const peer of peers) peer.dispatchEvent(new MessageEvent('message', { data, origin: fromOrigin }));
  }
  return { channelFactory, inject, origin, sent };
}

test('channel handshake isolates peers, types, correlation, expiry and origin', async () => {
  const { channelFactory, inject, origin, sent } = fakeChannels();
  const options = { channelName: 'previews', channelFactory, originCheck: (value) => value === origin };
  const a = createChannelBridge(options);
  const b = createChannelBridge(options);
  const c = createChannelBridge(options);
  let reply;
  try {
    c.onRequest('prepare', () => assert.fail('Request reached the wrong address'));
    b.onRequest('prepare', (message, send) => {
      reply = send;
      assert.deepEqual(message.payload, { id: 'doc' });
    });
    let settled = false;
    const pending = a.request(b.address, 'prepare', { id: 'doc' }).then((value) => { settled = true; return value; });
    const { version, id, expiresAt } = sent[0];
    const response = { version, id, expiresAt, kind: 'response', from: b.address, to: a.address, type: 'prepare', payload: 'forged' };
    inject({ ...response, from: c.address });
    inject({ ...response, to: c.address });
    inject({ ...response, type: 'other' });
    inject({ ...response, id: `${id}-other` });
    inject({ ...response, expiresAt: Date.now() - 1 });
    inject({ ...response, version: 99 });
    inject(response, 'https://foreign.test');
    await tick();
    assert.equal(settled, false);
    assert.equal(reply('ready'), true);
    assert.equal(reply('duplicate'), false);
    assert.deepEqual(await pending, { ...response, payload: 'ready' });
  } finally {
    for (const peer of [a, b, c]) peer.close();
  }
});

test('channel clears timed-out and closed waits and ignores expired requests', async () => {
  const { channelFactory, inject, origin } = fakeChannels();
  // The timeout must comfortably exceed fake-channel delivery under a loaded parallel test run.
  const options = { channelName: 'previews', channelFactory, originCheck: (value) => value === origin, timeoutMs: 200 };
  const a = createChannelBridge(options);
  const b = createChannelBridge(options);
  try {
    let reply;
    let deadline;
    const unsubscribe = b.onRequest('late', (request, send) => { deadline = request.expiresAt; reply = send; });
    assert.equal(await a.request(b.address, 'late'), null);
    if (Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, deadline - Date.now() + 1));
    assert.equal(reply('too late'), false);
    assert.equal(unsubscribe(), true);
    b.onRequest('late', () => assert.fail('Expired request dispatched'));
    inject({ version: 1, kind: 'request', to: b.address, from: a.address, type: 'late', id: 'old', expiresAt: Date.now() - 1 });
    const pending = a.request(b.address, 'unhandled');
    a.close();
    assert.equal(await pending, null);
  } finally {
    a.close();
    b.close();
  }
});

const schema = {
  name: { type: 'string', trim: true, minLength: 2, maxLength: 12 },
  workers: { type: 'integer', min: 1, max: 8 },
  ratio: { type: 'number', min: 0, max: 1 },
  enabled: { type: 'boolean' },
  mode: { type: 'enum', values: ['local', 'remote'], default: 'local' },
  extra: { type: 'json' },
  optional: { type: 'string', required: false },
};
const rawSettings = Object.freeze({ name: '  sample ', workers: '2', ratio: '0.5', enabled: 'false', extra: '{"limit":3}' });
const normalizedSettings = { name: 'sample', workers: 2, ratio: 0.5, enabled: false, mode: 'local', extra: { limit: 3 } };

test('schema normalization handles all types, constraints, defaults and undeclared fields', () => {
  assert.deepEqual(validateForm(schema, { ...rawSettings, expected_rev: 999 }), { valid: true, normalized: normalizedSettings, errors: {} });
  const bad = validateForm(schema, { name: 'X', workers: '2.5', ratio: 'Infinity', enabled: 'yes', mode: 'other', extra: '{' });
  assert.equal(bad.valid, false);
  assert.deepEqual(Object.keys(bad.errors), ['name', 'workers', 'ratio', 'enabled', 'mode', 'extra']);
  assert.deepEqual(bad.normalized, {});
  assert.equal(validateField(schema.workers, '9').valid, false);
  assert.equal(validateField(schema.ratio, false).valid, false);
  assert.equal(validateField(schema.enabled, false).normalized, false);
  assert.equal(validateField({ type: 'other', required: false }, undefined).valid, false);
});

test('settings validates before POST and only a confirmed response advances the base', async () => {
  const states = [];
  const posts = [];
  const successes = [];
  const controller = createSettingsController({
    endpoint: '/api/settings', schema, initialRev: 7,
    api: { postJson: async (path, body) => { posts.push([path, body]); return classifyApiResult({ status: 200 }, { rev: 8 }); } },
    buildPayload: (values) => ({ values, expected_rev: 999 }),
    onStateChange: (state) => states.push(state), onSuccess: (result) => successes.push(result.data.rev),
  });
  assert.deepEqual(controller.state, { saving: false, dirty: false, rev: 7, error: null, status: 'idle' });
  assert.equal((await controller.save({})).kind, 'validation');
  assert.equal(posts.length, 0);
  assert.equal(controller.state.dirty, true);
  assert.equal((await controller.save(rawSettings)).kind, 'ok');
  assert.deepEqual(posts, [['/api/settings', { values: normalizedSettings, expected_rev: 7 }]]);
  assert.deepEqual(controller.state, { saving: false, dirty: false, rev: 8, error: null, status: 'ok' });
  assert.equal(states[1].saving, true);
  assert.equal(states.at(-1).saving, false);
  assert.deepEqual(successes, [8]);
});

test('settings conflicts, auth, network/throw, and missing revision preserve the draft and release saving', async () => {
  const values = { ...rawSettings };
  for (const [status, kind, data] of [[409, 'conflict', { rev: 12 }], [401, 'auth', null],
    [0, 'network', null], [422, 'validation', null], [200, 'http', {}]]) {
    const states = [];
    const controller = createSettingsController({
      endpoint: '/api/settings', schema, initialRev: 7,
      api: { postJson: async () => {
        if (!status) throw new Error('Transport rejected');
        return classifyApiResult({ status }, data);
      } },
      onStateChange: (state) => states.push(state), onSuccess: () => assert.fail('Save was not confirmed'),
    });
    assert.equal((await controller.save(values)).kind, kind);
    assert.equal(states[0].saving, true);
    assert.equal(controller.state.saving, false);
    assert.equal(states.at(-1).saving, false);
    assert.equal(controller.state.rev, 7);
    assert.equal(controller.state.dirty, true);
    assert.equal(controller.state.status, kind);
    assert.ok(controller.state.error);
    assert.deepEqual(values, rawSettings);
  }
});

test('settings rejects overlapping saves and leaves newer edits dirty after success', async () => {
  const response = Promise.withResolvers();
  const controller = createSettingsController({ endpoint: '/api/settings', schema, initialRev: 7,
    api: { postJson: () => response.promise } });
  const save = controller.save(rawSettings);
  assert.equal((await controller.save(rawSettings)).kind, 'busy');
  controller.markDirty();
  response.resolve(classifyApiResult({ status: 200 }, { rev: 8 }));
  await save;
  assert.equal(controller.state.rev, 8);
  assert.equal(controller.state.dirty, true);
  assert.equal(controller.state.saving, false);
});

test('settings restores saving when injected build or success callbacks throw', async () => {
  const failure = new Error('Adapter failure');
  const fail = () => { throw failure; };
  for (const callback of ['buildPayload', 'onSuccess']) {
    const controller = createSettingsController({ endpoint: '/api/settings', schema,
      api: { postJson: async () => classifyApiResult({ status: 200 }, { rev: 8 }) }, [callback]: fail });
    await assert.rejects(controller.save(rawSettings), (error) => error === failure);
    assert.equal(controller.state.saving, false);
    assert.equal(controller.state.dirty, callback === 'buildPayload');
    assert.equal(controller.state.rev, callback === 'buildPayload' ? null : 8);
  }
});

test('strip menu refuses empty open, wraps focus, and exposes both status flags and accessibility text', () => {
  const effects = [];
  const menu = createStripMenuController({
    onOpenEffect: (state) => effects.push(['open', state.focusedIndex]),
    onCloseEffect: (state) => effects.push(['close', state.focusedIndex]),
    onSelect: (item) => effects.push(['select', item.id]),
  });
  assert.equal(menu.openMenu(), false);
  assert.equal(menu.selectFocused(), null);
  assert.equal(menu.moveFocus(1), -1);
  menu.setItems([{ id: 'a', active: true, alert: true }, { id: 'b' }, { id: 'c' }]);
  assert.deepEqual(menu.state.statusMap.get('a'), { active: true, alert: true });
  assert.deepEqual(menu.getTriggerState(), {
    active: true, alert: true, activeAndAlert: true, ariaExpanded: 'false', badgeLabel: 'Active; needs attention',
  });
  assert.equal(menu.toggleMenu(), true);
  assert.equal(menu.getTriggerState().ariaExpanded, 'true');
  assert.equal(menu.openMenu(), false);
  assert.equal(menu.moveFocus(-1), 2);
  assert.equal(menu.moveFocus(4), 0);
  assert.equal(menu.moveFocus(1), 1);
  assert.equal(menu.selectFocused().id, 'b');
  assert.equal(menu.state.open, false);
  assert.equal(menu.state.focusedIndex, -1);
  assert.equal(menu.state.activeId, 'a');
  assert.equal(menu.closeMenu(), false);
  assert.deepEqual(effects, [['open', 0], ['close', -1], ['select', 'b']]);
});

test('strip updates preserve focused identity, isolate snapshots and close on removal', () => {
  const closes = [];
  const menu = createStripMenuController({ onCloseEffect: (state) => closes.push(state) });
  menu.setItems([{ id: 0 }, { id: 1, alert: true }], { activeId: 0 });
  assert.equal(menu.getTriggerState().activeAndAlert, true);
  menu.openMenu();
  menu.moveFocus(1);
  menu.setItems([{ id: 1 }, { id: 0 }], { activeId: 0 });
  assert.equal(menu.state.focusedIndex, 0);
  const detached = menu.state;
  detached.items.pop();
  detached.statusMap.clear();
  assert.equal(menu.state.items.length, 2);
  assert.equal(menu.state.statusMap.size, 2);
  assert.throws(() => menu.setItems([{ id: 0 }, { id: 0 }]), TypeError);
  assert.equal(menu.state.open, true);
  menu.setItems([]);
  assert.equal(closes.length, 1);
  assert.equal(closes[0].focusedIndex, -1);
  assert.equal(menu.state.activeId, null);
  assert.equal(menu.getTriggerState().badgeLabel, '');
});

function operations(value, overrides = {}) {
  return { prepare: () => value, verify: () => true, commit: () => {}, dispose: () => {}, ...overrides };
}

test('transaction keeps the active view through verify failure and disposes the rejected staging', async () => {
  const tx = createPreparedTransaction();
  const disposed = [];
  assert.deepEqual(await tx.run(operations('original')), { status: 'committed', generation: 1, value: 'original' });
  const result = await tx.run(operations('replacement', {
    verify: (staged, context) => {
      assert.equal(staged, 'replacement');
      assert.equal(context.previous, 'original');
      assert.equal(tx.active, 'original');
      return false;
    },
    commit: () => assert.fail('Unverified staging committed'), dispose: (value) => disposed.push(value),
  }));
  assert.deepEqual(result, { status: 'rejected', generation: 2 });
  assert.deepEqual(disposed, ['replacement']);
  assert.equal(tx.active, 'original');
});

test('transaction discards a late older prepare without verifying or clobbering a newer commit', async () => {
  const tx = createPreparedTransaction();
  const old = Promise.withResolvers();
  const disposed = [];
  let previousSignal;
  const waiting = tx.run(operations(null, {
    prepare: (context) => { previousSignal = context.signal; return old.promise; },
    verify: () => assert.fail('Superseded staging verified'), commit: () => assert.fail('Older generation committed'),
    dispose: (value) => disposed.push(value),
  }));
  const committed = await tx.run(operations('new'));
  assert.equal(previousSignal.aborted, true);
  assert.equal(committed.status, 'committed');
  old.resolve('old');
  assert.deepEqual(await waiting, { status: 'superseded', generation: 1 });
  assert.equal(tx.generation, 2);
  assert.equal(tx.active, 'new');
  assert.deepEqual(disposed, ['old']);
});

test('transaction fences cancel and external abort during verification; errors still dispose staging', async () => {
  const tx = createPreparedTransaction();
  const disposed = [];
  const dispose = (value) => disposed.push(value);
  await tx.run(operations('original'));
  for (const external of [false, true]) {
    const entered = Promise.withResolvers();
    const verify = Promise.withResolvers();
    const controller = new AbortController();
    const pending = tx.run(operations('pending', {
      signal: controller.signal, dispose,
      verify: (_, context) => { entered.resolve(context.signal); return verify.promise; },
      commit: () => assert.fail('Canceled transaction committed'),
    }));
    const signal = await entered.promise;
    if (external) controller.abort();
    else tx.cancel();
    assert.equal(signal.aborted, true);
    verify.resolve(true);
    assert.equal((await pending).status, 'aborted');
  }
  const failure = new Error('Verification failed');
  await assert.rejects(tx.run(operations('broken', { verify: () => { throw failure; }, dispose })), (error) => error === failure);
  assert.deepEqual(disposed, ['pending', 'pending', 'broken']);
  assert.equal(tx.active, 'original');
});

test('tokens enforce exact 4 tiers, green active and red alert palette, no banned rules, and non-colliding focus ring', async () => {
  const css = await readFile(new URL('../shared/tokens.css', import.meta.url), 'utf8');
  const tiers = [...css.matchAll(/\.ctl-([a-z0-9-]+)\s*\{/g)].map((m) => m[1]);
  assert.deepEqual(tiers, ['xs', 'sm', 'md', 'lg']);
  assert.match(css, /color-scheme:\s*dark;/);
  const vars = Object.fromEntries([...css.matchAll(/--([\w-]+):\s*([^;]+);/g)].map(([, key, value]) => [key, value]));
  assert.equal(vars.surface, '#1e1e1e');
  for (const [tier, [height, radius]] of Object.entries({ xs: [20, 5], sm: [26, 6], md: [32, 7], lg: [44, 10] })) {
    assert.equal(vars[`ctl-${tier}-h`], `${height}px`);
    assert.equal(vars[`ctl-${tier}-r`], `${radius}px`);
  }
  const rgb = (hex) => hex.match(/[\da-f]{2}/gi).map((n) => Number.parseInt(n, 16));
  const luminance = (rgb) => rgb.reduce((sum, value, i) => {
    const channel = value / 255;
    return sum + [.2126, .7152, .0722][i] * (channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4);
  }, 0);
  for (const state of ['active', 'alert']) {
    const bg = rgb(vars[`status-${state}-bg`]);
    const fg = rgb(vars[`status-${state}-fg`]);
    const hue = state === 'active' ? 1 : 0;
    for (const color of [bg, fg]) assert.equal(color[hue], Math.max(...color));
    assert.ok((luminance(fg) + .05) / (luminance(bg) + .05) >= 4.5, state);
  }
  assert.doesNotMatch(css, /amber|yellow|neon|badge-dot|status-dot/i);
  const focusRule = css.match(/:focus-visible\s*\{([^}]+)\}/)?.[1] ?? '';
  const combinedRule = css.match(/\.is-active\.is-alert\s*\{([^}]+)\}/)?.[1] ?? '';
  assert.match(focusRule, /box-shadow:[^;]*var\(--focus-ring\)/);
  assert.doesNotMatch(focusRule, /outline:[^;]*var\(--focus-ring\)/);
  assert.match(combinedRule, /outline:\s*2px solid var\(--status-active-accent\);/);
  assert.match(combinedRule, /outline-offset:\s*-2px;/);
  assert.doesNotMatch(combinedRule, /box-shadow:/);
});

test('API classifies mid-body stream errors as network, validates headers consistently, and skips auth on caller abort', async () => {
  const auth = [];
  const api = createApiClient({
    fetchImpl: async () => new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('{"partial":'));
        controller.error(new TypeError('Stream reset'));
      },
    }), { status: 200 }),
    onAuthRequired: (result) => auth.push(result),
  });
  const streamFail = await api.getJson('/api/stream');
  assert.equal(streamFail.ok, false);
  assert.equal(streamFail.kind, 'network');
  assert.equal(streamFail.status, 0);
  assert.equal(streamFail.data, null);

  const badHeaders = { 'Bad\nHeader': 'x' };
  const badGet = await api.requestJson('/api/items', { headers: badHeaders });
  const badPost = await api.postJson('/api/items', { ok: true }, { headers: badHeaders });
  assert.equal(badGet.kind, 'validation');
  assert.equal(badPost.kind, 'validation');
  assert.equal(badGet.error, badPost.error);

  const abort = new AbortController();
  const decodeStarted = Promise.withResolvers();
  const authApi = createApiClient({
    fetchImpl: async (_, { signal }) => ({
      status: 401,
      json: () => {
        decodeStarted.resolve();
        return new Promise((_, reject) => signal.addEventListener('abort', () => reject(new Error('Aborted')), { once: true }));
      },
    }),
    onAuthRequired: (result) => auth.push(result),
  });
  const pending401 = authApi.getJson('/api/secret', { signal: abort.signal });
  await decodeStarted.promise;
  abort.abort();
  const abortedResult = await pending401;
  assert.equal(abortedResult.kind, 'network');
  assert.equal(abortedResult.error, 'Request aborted.');
  assert.equal(auth.length, 0);
});

test('KeyedWriteQueue distinguishes explicit undefined key from omitted-arg drain and pendingCount', async () => {
  const queue = new KeyedWriteQueue();
  const undefGate = Promise.withResolvers();
  const otherGate = Promise.withResolvers();
  const u = queue.enqueue(undefined, () => undefGate.promise);
  const o = queue.enqueue('other', () => otherGate.promise);
  assert.equal(queue.pendingCount(undefined), 1);
  assert.equal(queue.pendingCount('other'), 1);
  assert.equal(queue.pendingCount(), 2);

  let undefDrained = false;
  let allDrained = false;
  const pUndef = queue.drain(undefined).then(() => { undefDrained = true; });
  const pAll = queue.drain().then(() => { allDrained = true; });
  undefGate.resolve('u');
  await pUndef;
  await u;
  await tick();
  assert.equal(undefDrained, true);
  assert.equal(allDrained, false);
  assert.equal(queue.pendingCount(undefined), 0);
  assert.equal(queue.pendingCount(), 1);

  otherGate.resolve('o');
  await pAll;
  await o;
  assert.equal(allDrained, true);
  assert.equal(queue.pendingCount(), 0);
});

test('watch readyState CLOSED stops source once and reconnectWithCursor(null) strips existing after param', () => {
  const sources = [];
  const statuses = [];
  const watch = createWatchClient({
    url: '/api/watch?view=main&after=99#tail',
    initialCursor: 10,
    eventSourceFactory: (url) => {
      const source = new FakeSource();
      sources.push({ source, url });
      return source;
    },
    onStatus: (status) => statuses.push(status),
  });
  assert.equal(sources[0].url, '/api/watch?view=main&after=10#tail');
  sources[0].source.readyState = 2;
  sources[0].source.emit('error');
  assert.equal(sources[0].source.closes, 1);
  assert.deepEqual(statuses, ['connecting', 'closed']);
  watch.close();
  assert.deepEqual(statuses, ['connecting', 'closed']);

  watch.reconnectWithCursor(null);
  assert.equal(watch.lastSeq, null);
  assert.equal(sources[1].url, '/api/watch?view=main#tail');

  const failingWatch = createWatchClient({
    url: '/api/watch?after=5',
    initialCursor: 2,
    eventSourceFactory: (url) => {
      const source = new FakeSource();
      sources.push({ source, url });
      return source;
    },
  });
  const broken = new FakeSource();
  let calls = 0;
  const origAdd = broken.addEventListener.bind(broken);
  broken.addEventListener = (type, listener) => {
    calls++;
    if (calls === 3) throw new Error('Listener registration failed');
    return origAdd(type, listener);
  };
  let returnedBroken = false;
  const guarded = createWatchClient({
    url: '/api/watch',
    initialCursor: 4,
    eventSourceFactory: () => {
      if (returnedBroken) return broken;
      returnedBroken = true;
      return new FakeSource();
    },
  });
  assert.throws(() => guarded.reconnectWithCursor(9), /Listener registration failed/);
  assert.equal(guarded.lastSeq, 4);
  assert.equal(broken.closes, 1);
  failingWatch.close();
  guarded.close();
  watch.close();
});

test('channel bridge fails closed by default, validates originCheck, handles throws, and latches re-entrant reply', async () => {
  const { channelFactory, inject, origin } = fakeChannels();
  assert.throws(() => createChannelBridge({ channelName: 'bad', channelFactory, originCheck: 'not-a-fn' }), TypeError);

  // Without globalThis.location.origin (Node), omitted originCheck fails closed.
  const noOriginA = createChannelBridge({ channelName: 'closed', channelFactory, timeoutMs: 15 });
  const noOriginB = createChannelBridge({ channelName: 'closed', channelFactory, timeoutMs: 15 });
  let dispatched = 0;
  noOriginB.onRequest('ping', () => { dispatched++; });
  try {
    assert.equal(await noOriginA.request(noOriginB.address, 'ping'), null);
    inject({ version: 1, kind: 'request', from: noOriginA.address, to: noOriginB.address, type: 'ping', id: 'n1', expiresAt: Date.now() + 5000 }, 'null');
    inject({ version: 1, kind: 'request', from: noOriginA.address, to: noOriginB.address, type: 'ping', id: 'n2', expiresAt: Date.now() + 5000 }, origin);
    assert.equal(dispatched, 0);
  } finally {
    noOriginA.close();
    noOriginB.close();
  }

  // With browser location.origin present, omitted originCheck accepts same origin only and rejects 'null' & foreign.
  const prevLocation = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { value: { origin }, configurable: true, writable: true });
  const domA = createChannelBridge({ channelName: 'dom', channelFactory, timeoutMs: 50 });
  const domB = createChannelBridge({ channelName: 'dom', channelFactory, timeoutMs: 50 });
  const seen = [];
  domB.onRequest('echo', (msg, reply) => { seen.push(msg.payload); reply(msg.payload); });
  try {
    inject({ version: 1, kind: 'request', from: domA.address, to: domB.address, type: 'echo', id: 'x1', expiresAt: Date.now() + 5000, payload: 'null-origin' }, 'null');
    inject({ version: 1, kind: 'request', from: domA.address, to: domB.address, type: 'echo', id: 'x2', expiresAt: Date.now() + 5000, payload: 'foreign' }, 'https://evil.test');
    assert.deepEqual(seen, []);
    const res = await domA.request(domB.address, 'echo', 'same');
    assert.equal(res.payload, 'same');
    assert.deepEqual(seen, ['same']);
  } finally {
    domA.close();
    domB.close();
    if (prevLocation) Object.defineProperty(globalThis, 'location', prevLocation);
    else delete globalThis.location;
  }

  // Throwing originCheck fails closed.
  const throwA = createChannelBridge({ channelName: 'throw', channelFactory, originCheck: () => { throw new Error('boom'); }, timeoutMs: 15 });
  const throwB = createChannelBridge({ channelName: 'throw', channelFactory, originCheck: () => { throw new Error('boom'); }, timeoutMs: 15 });
  let throwHits = 0;
  throwB.onRequest('ping', () => { throwHits++; });
  try {
    assert.equal(await throwA.request(throwB.address, 'ping'), null);
    assert.equal(throwHits, 0);
  } finally {
    throwA.close();
    throwB.close();
  }

  // Synchronous postMessage throw cleans up waiter timer immediately.
  let postThrowCount = 0;
  let clearedTimers = 0;
  const origClearTimeout = globalThis.clearTimeout;
  globalThis.clearTimeout = (handle) => {
    clearedTimers++;
    return origClearTimeout(handle);
  };
  const failFactory = () => {
    const target = new EventTarget();
    target.close = () => {};
    target.postMessage = () => {
      postThrowCount++;
      throw new Error('postMessage failed');
    };
    return target;
  };
  const failBridge = createChannelBridge({ channelName: 'fail', channelFactory: failFactory, originCheck: () => true, timeoutMs: 60000 });
  try {
    await assert.rejects(failBridge.request('peer-1', 'op', {}), /postMessage failed/);
    assert.equal(postThrowCount, 1);
    assert.equal(clearedTimers, 1);
  } finally {
    globalThis.clearTimeout = origClearTimeout;
    failBridge.close();
  }

  // Re-entrant reply() inside postMessage dispatch transmits at most once.
  let replyCount = 0;
  const peers = new Set();
  const reentrantFactory = () => {
    const peer = new EventTarget();
    peer.close = () => peers.delete(peer);
    peer.postMessage = (data) => {
      if (data.kind === 'response') replyCount++;
      for (const other of peers) {
        if (other !== peer) other.dispatchEvent(new MessageEvent('message', { data: structuredClone(data), origin }));
      }
    };
    peers.add(peer);
    return peer;
  };
  const rA = createChannelBridge({ channelName: 'reent', channelFactory: reentrantFactory, originCheck: (v) => v === origin, timeoutMs: 100 });
  const rB = createChannelBridge({ channelName: 'reent', channelFactory: reentrantFactory, originCheck: (v) => v === origin, timeoutMs: 100 });
  let savedReply;
  rB.onRequest('once', (_, reply) => {
    savedReply = reply;
    const first = reply('first');
    assert.equal(first, true);
  });
  let reentrantReturn;
  try {
    const [peerA] = [...peers];
    peerA.addEventListener('message', () => {
      if (savedReply) reentrantReturn = savedReply('second');
    });
    const res = await rA.request(rB.address, 'once', {});
    assert.equal(res.payload, 'first');
    assert.equal(reentrantReturn, false);
    assert.equal(replyCount, 1);
  } finally {
    rA.close();
    rB.close();
  }
});

test('validateField handles null bounds, untrimmed whitespace strings, and rejects non-decimal numeric literals', () => {
  assert.deepEqual(validateField({ type: 'string', minLength: null, maxLength: null }, 'hello'), { valid: true, normalized: 'hello', errors: [] });
  assert.deepEqual(validateField({ type: 'integer', min: null, max: null }, '42'), { valid: true, normalized: 42, errors: [] });
  assert.deepEqual(validateField({ type: 'number', min: null, max: null }, '-3.5'), { valid: true, normalized: -3.5, errors: [] });

  assert.deepEqual(validateField({ type: 'string', trim: false }, '   '), { valid: true, normalized: '   ', errors: [] });
  assert.equal(validateField({ type: 'string', trim: false, required: true }, '').valid, false);
  assert.equal(validateField({ type: 'string', trim: true, required: true }, '   ').valid, false);

  for (const bad of ['0x10', '0X10', '0b101', '0B101', '0o77', '0O77', '1_000']) {
    assert.equal(validateField({ type: 'integer' }, bad).valid, false, `integer should reject ${bad}`);
    assert.equal(validateField({ type: 'number' }, bad).valid, false, `number should reject ${bad}`);
  }
  assert.equal(validateField({ type: 'number' }, '1e3').normalized, 1000);
});

test('settings clears saving before onSuccess, validates buildPayload object, and supports sync() after 409 conflict', async () => {
  let forceConflict = true;
  let seenSavingInSuccess;
  let nestedResult;
  const controller = createSettingsController({
    endpoint: '/api/settings',
    schema,
    initialRev: 7,
    api: {
      postJson: async (_, payload) => {
        if (forceConflict) return classifyApiResult({ status: 409 }, { rev: 12 });
        return classifyApiResult({ status: 200 }, { rev: payload.expected_rev + 1 });
      },
    },
    onSuccess: async (_res, state) => {
      seenSavingInSuccess = state.saving;
      if (state.rev === 13) {
        nestedResult = await controller.save(rawSettings);
      }
    },
  });

  const conflict = await controller.save(rawSettings);
  assert.equal(conflict.kind, 'conflict');
  assert.equal(controller.state.rev, 7);
  assert.equal(controller.state.dirty, true);

  controller.sync({ rev: 12 });
  assert.deepEqual(controller.state, { saving: false, dirty: false, rev: 12, error: null, status: 'idle' });
  forceConflict = false;
  const ok = await controller.save(rawSettings);
  assert.equal(ok.kind, 'ok');
  assert.equal(seenSavingInSuccess, false);
  assert.equal(nestedResult.kind, 'ok');
  assert.equal(controller.state.rev, 14);
  assert.equal(controller.state.saving, false);

  // buildPayload returning non-plain objects fails cleanly without leaving saving stuck.
  for (const badPayload of [null, 'str', 123, [1, 2]]) {
    const badCtrl = createSettingsController({
      endpoint: '/api/settings',
      schema,
      initialRev: 1,
      api: { postJson: async () => classifyApiResult({ status: 200 }, { rev: 2 }) },
      buildPayload: () => badPayload,
    });
    await assert.rejects(badCtrl.save(rawSettings), TypeError);
    assert.equal(badCtrl.state.saving, false);
    assert.equal(badCtrl.state.status, 'validation');
  }

  // Exact empty-string rev is accepted by sync() for missing_optional CAS policies, while whitespace is rejected
  // and POST save responses still require a non-empty revision.
  const optPosts = [];
  const optCtrl = createSettingsController({
    endpoint: '/api/admin/policy/compaction',
    schema,
    api: {
      postJson: async (path, payload) => {
        optPosts.push([path, payload]);
        return classifyApiResult({ status: 200 }, { rev: 'sha256:first-commit' });
      },
    },
  });
  optCtrl.sync({ rev: '' });
  assert.equal(optCtrl.state.rev, '');
  assert.throws(() => optCtrl.sync({ rev: '   ' }), TypeError);
  const firstSave = await optCtrl.save(rawSettings);
  assert.equal(firstSave.ok, true);
  assert.equal(optPosts[0][1].expected_rev, '');
  assert.equal(optCtrl.state.rev, 'sha256:first-commit');

  const badSaveRespCtrl = createSettingsController({
    endpoint: '/api/admin/policy/compaction',
    schema,
    initialRev: '',
    api: {
      postJson: async () => classifyApiResult({ status: 200 }, { rev: '' }),
    },
  });
  const emptyRevSave = await badSaveRespCtrl.save(rawSettings);
  assert.equal(emptyRevSave.ok, false);
  assert.equal(emptyRevSave.kind, 'http');
});

test('strip menu skips stale onOpenEffect on re-entrant closeMenu and keeps item.active consistent with statusMap', () => {
  const effects = [];
  let menu;
  menu = createStripMenuController({
    onStateChange: (state) => {
      if (state.open) menu.closeMenu();
    },
    onOpenEffect: () => effects.push('open'),
    onCloseEffect: () => effects.push('close'),
  });
  menu.setItems([{ id: 'a', active: true }, { id: 'b', active: false }], { activeId: 'b' });
  assert.equal(menu.state.items[0].active, false);
  assert.equal(menu.state.items[1].active, true);
  assert.equal(menu.state.statusMap.get('a').active, false);
  assert.equal(menu.state.statusMap.get('b').active, true);

  menu.openMenu();
  assert.equal(menu.state.open, false);
  assert.deepEqual(effects, ['close']);
});

test('transaction guards pre-abort, re-entrant abort cancel, sync-only commit, and never swallows commit throws', async () => {
  const tx = createPreparedTransaction();
  await assert.rejects(tx.run({ prepare: 'bad', verify: () => true, commit: () => {} }), TypeError);

  // Pre-aborted signal must NOT kill an active pending run or increment generation.
  const gate = Promise.withResolvers();
  let run1Aborted = false;
  const run1 = tx.run(operations('first', {
    prepare: (ctx) => {
      ctx.signal.addEventListener('abort', () => { run1Aborted = true; });
      return gate.promise;
    },
  }));
  const preAborted = new AbortController();
  preAborted.abort();
  const preResult = await tx.run(operations('ignored', { signal: preAborted.signal }));
  assert.deepEqual(preResult, { status: 'aborted', generation: 1 });
  assert.equal(tx.generation, 1);
  assert.equal(run1Aborted, false);
  gate.resolve('first');
  assert.deepEqual(await run1, { status: 'committed', generation: 1, value: 'first' });

  // Re-entrant tx.cancel() inside prior run's abort listener must NOT kill the new run.
  const gateA = Promise.withResolvers();
  const runA = tx.run(operations('A', {
    prepare: (ctx) => {
      ctx.signal.addEventListener('abort', () => tx.cancel());
      return gateA.promise;
    },
  }));
  const runB = await tx.run(operations('B'));
  assert.deepEqual(runB, { status: 'committed', generation: 3, value: 'B' });
  gateA.resolve('A');
  assert.deepEqual(await runA, { status: 'superseded', generation: 2 });

  // Commit error propagates even if the external signal aborts during commit.
  const extAbort = new AbortController();
  const commitErr = new Error('DOM swap failed');
  const disposed = [];
  await assert.rejects(
    tx.run(operations('bad-commit', {
      signal: extAbort.signal,
      commit: () => {
        extAbort.abort();
        throw commitErr;
      },
      dispose: (v) => disposed.push(v),
    })),
    (err) => err === commitErr,
  );
  assert.deepEqual(disposed, ['bad-commit']);
  assert.equal(tx.active, 'B');

  // Async commit is rejected with TypeError and disposes staged value.
  await assert.rejects(
    tx.run(operations('async-commit', {
      commit: async () => {},
      dispose: (v) => disposed.push(v),
    })),
    TypeError,
  );
  assert.deepEqual(disposed, ['bad-commit', 'async-commit']);
  assert.equal(tx.active, 'B');
});

test('confirmUnload: an unload is a reload until the window is known gone (one rule for every detached window)', async () => {
  const { confirmUnload, UNLOAD_GRACE } = await import('../shared/window-lease.js');
  const scheduled = [];
  const later = (fn, ms) => { scheduled.push({ fn, ms }); return scheduled.length; };
  const run = () => { const { fn } = scheduled.shift(); fn(); };

  // A live reference: short wait, then .closed decides. Still open = reloading, nothing settles.
  let gone = 0;
  const ref = { closed: false };
  confirmUnload({ later, ref, stillPending: () => true, onGone: () => { gone += 1; } });
  assert.equal(scheduled[0].ms, UNLOAD_GRACE.withRef);
  run();
  assert.equal(gone, 0, 'an open window that unloaded is reloading, not gone');
  ref.closed = true;
  confirmUnload({ later, ref, stillPending: () => true, onGone: () => { gone += 1; } });
  run();
  assert.equal(gone, 1, 'a closed reference settles the window as gone');

  // No reference (the opener reloaded): the longer grace, and a re-announced window is kept.
  let pending = true;
  confirmUnload({ later, ref: null, stillPending: () => pending, onGone: () => { gone += 1; } });
  assert.equal(scheduled[0].ms, UNLOAD_GRACE.withoutRef);
  pending = false;
  run();
  assert.equal(gone, 1, 'the reloaded page claimed again within the grace period');
  confirmUnload({ later, ref: null, stillPending: () => true, onGone: () => { gone += 1; } });
  run();
  assert.equal(gone, 2, 'silence through the grace period means the window is gone');

  assert.throws(() => confirmUnload({ later, stillPending: () => true }), TypeError);
});
