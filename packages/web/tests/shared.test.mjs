import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { classifyApiResult, createApiClient, KeyedWriteQueue } from '../shared/api.js';
import { createWatchClient, WaiterRegistry } from '../shared/events.js';
import { validateField } from '../shared/settings.js';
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
  stage2.resolve();
  await two;
  await tick();
  assert.equal(drained, false);
  late.resolve();
  await drain;
});

test('a rejected write propagates to its caller and does not poison its lane', async () => {
  const queue = new KeyedWriteQueue();
  const failure = new Error('Write failed');
  const rejected = queue.enqueue('page', () => { throw failure; });
  const next = queue.enqueue('page', () => 'written');
  await assert.rejects(rejected, (error) => error === failure);
  assert.equal(await next, 'written');
  await queue.drain('page');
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

test('watch admits named frames once, preserving explicit payload type and a custom resume cursor', () => {
  const frames = [], calls = [];
  const watch = createWatchClient({ url: '/watch?after=legacy&cursor=2', initialCursor: 3,
    cursorParam: 'cursor', eventNames: ['message', 'delta', 'delta'], onEvent: (data) => frames.push(data),
    eventSourceFactory: (url) => { const source = new FakeSource(); calls.push({ url, source }); return source; },
  });
  assert.equal(calls[0].url, '/watch?after=legacy&cursor=3');
  calls[0].source.emit('delta', '{"text":"first"}', '4');
  calls[0].source.emit('delta', '{"type":"override"}', '5');
  calls[0].source.emit('unlisted', '{}', '100');
  assert.deepEqual(frames, [{ type: 'delta', text: 'first' }, { type: 'override' }]);
  watch.reconnectWithCursor();
  assert.equal(calls[1].url, '/watch?after=legacy&cursor=5');
  calls[0].source.emit('delta', '{"text":"retired"}', '6');
  assert.equal(frames.length, 2);
  watch.close();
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

test('strip menu refuses empty open, isolates snapshots, and exposes both status flags and accessibility text', () => {
  const states = [];
  const menu = createStripMenuController({ onStateChange: (state) => states.push(state) });
  assert.equal(menu.openMenu(), false);
  menu.setItems([{ id: 0, alert: true }, { id: 1, active: true }], { activeId: 0 });
  assert.deepEqual(menu.state.items.map(({ active }) => active), [true, false]);
  assert.deepEqual(menu.getTriggerState(), {
    active: true, alert: true, activeAndAlert: true, ariaExpanded: 'false', badgeLabel: 'Active; needs attention',
  });
  assert.equal(menu.toggleMenu(), true);
  assert.equal(menu.getTriggerState().ariaExpanded, 'true');
  assert.equal(menu.openMenu(), false);
  menu.state.items.pop();
  assert.equal(menu.state.items.length, 2);
  assert.throws(() => menu.setItems([{ id: 0 }, { id: 0 }]), TypeError);
  assert.equal(menu.state.open, true);
  menu.setItems([]);
  assert.deepEqual(states.map(({ open }) => open), [false, true, false]);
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

test('KeyedWriteQueue distinguishes explicit undefined key from omitted-arg drain', async () => {
  const queue = new KeyedWriteQueue();
  const undefGate = Promise.withResolvers();
  const otherGate = Promise.withResolvers();
  const u = queue.enqueue(undefined, () => undefGate.promise);
  const o = queue.enqueue('other', () => otherGate.promise);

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

  otherGate.resolve('o');
  await pAll;
  await o;
  assert.equal(allDrained, true);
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
