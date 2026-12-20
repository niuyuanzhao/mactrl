import assert from 'node:assert/strict';
import test from 'node:test';
import {
  LIVE_EVENTS_URL,
  createPushController,
  liveNotificationSupported,
  notificationsSupported,
  pushSupported,
} from '../notifications/push.js';
import { installNotificationHandlers } from '../entries/worker-entry.js';
import { createFakeDocument, createFakeEventSource, createFakeStorage, createFakeTimers, createFakeWindow, tick } from './helpers/fake-dom.mjs';

function makeButton() {
  const doc = createFakeDocument();
  const btn = doc.createElement('button');
  btn.hidden = true;
  return { doc, btn };
}

function makeFakeNotificationClass({ initialPermission = 'default', requestResult = 'granted' } = {}) {
  const created = [];
  let permission = initialPermission;
  function FakeNotification(title, options = {}) {
    const inst = { title, options: { ...options }, closed: false, onclick: null, close() { this.closed = true; } };
    created.push(inst);
    return inst;
  }
  Object.defineProperty(FakeNotification, 'permission', {
    get: () => permission,
    set: (v) => { permission = v; },
  });
  FakeNotification.requestPermission = async () => {
    permission = requestResult;
    return permission;
  };
  return { FakeNotification, created, setPermission: (v) => { permission = v; } };
}

const wakeInterval = 5 * 60_000;
const makeSub = (name) => {
  const endpoint = `https://push.example.test/${name}`;
  return { endpoint, toJSON: () => ({ endpoint }), unsubscribe: async () => true };
};

function pushHarness(t, { current = null, initialPermission = 'granted', post = () => ({ ok: true, data: { ok: true } }) } = {}) {
  const { doc, btn } = makeButton();
  const win = createFakeWindow({ document: doc });
  const { FakeNotification } = makeFakeNotificationClass({ initialPermission });
  const timers = createFakeTimers();
  const toasts = [];
  const posts = [];
  const lookups = [];
  const pushManager = {
    async getSubscription() { lookups.push(current); return current; },
    async subscribe() { current = makeSub('new'); return current; },
  };
  Object.assign(win, { isSecureContext: true, Notification: FakeNotification, PushManager: class {} });
  win.navigator.serviceWorker = { async register() { return { pushManager }; } };
  const ctrl = createPushController({
    api: {
      getJson: async () => ({ ok: true, data: { key: 'AQID' } }),
      async postJson(path, body) { posts.push([path, body]); return post(path, body); },
    },
    window: win, button: btn, notify: (msg) => toasts.push(msg), now: () => timers.now,
  });
  t.after(() => ctrl.dispose());
  return { ctrl, doc, btn, win, timers, toasts, posts, lookups, pushManager, setSub: (sub) => { current = sub; } };
}

function workerHarness({ pushManager, fetch, showNotification }) {
  const listeners = new Map();
  installNotificationHandlers({
    addEventListener: (name, fn) => listeners.set(name, fn),
    registration: { pushManager, showNotification },
    fetch,
  });
  return (name, props) => new Promise((resolve) => listeners.get(name)({ ...props, waitUntil: resolve }));
}

test('capability detection covers iOS/desktop Web Push, Tauri macOS shell, and blocks plain-HTTP remote pages', () => {
  const { FakeNotification } = makeFakeNotificationClass();
  const tauriWin = {
    isSecureContext: true,
    Notification: FakeNotification,
    __TAURI_INTERNALS__: { invoke: async () => true },
    navigator: { userAgent: 'Mozilla/5.0 (Macintosh)' },
  };
  assert.equal(pushSupported(tauriWin), false);
  assert.equal(liveNotificationSupported(tauriWin), true);
  assert.equal(notificationsSupported(tauriWin), true);

  const plainHttpRemote = {
    isSecureContext: false,
    Notification: FakeNotification,
    navigator: { userAgent: 'Mozilla/5.0 (X11; Linux x86_64)' },
  };
  assert.equal(pushSupported(plainHttpRemote), false);
  assert.equal(liveNotificationSupported(plainHttpRemote), false);
  assert.equal(notificationsSupported(plainHttpRemote), false);
});

test('init leaves an existing browser subscription unlit until the server confirms it, and retries after failure', async (t) => {
  const sub = makeSub('existing');
  const pending = Promise.withResolvers();
  const h = pushHarness(t, { current: sub, post: () => h.posts.length === 1 ? pending.promise : { ok: true } });
  const init = h.ctrl.init();
  await tick();
  assert.deepEqual(h.posts, [['/api/push/sub', { sub: sub.toJSON() }]]);
  assert.equal(h.ctrl.mode, null);
  assert.equal(h.btn.getAttribute('aria-pressed'), 'false');
  pending.resolve({ ok: false, status: 503 });
  assert.deepEqual(await init, { ok: false, mode: null, reason: 'sync_failed' });
  assert.equal(h.btn.getAttribute('aria-pressed'), 'false');
  assert.equal(h.btn.getAttribute('data-notify-mode'), null);
  assert.match(h.toasts.at(-1), /后台推送同步失败.*503/);

  h.win.dispatch('online');
  await tick();
  assert.deepEqual(h.posts, Array(2).fill(['/api/push/sub', { sub: sub.toJSON() }]));
  assert.equal(h.ctrl.mode, 'push');
  assert.equal(h.btn.getAttribute('data-notify-mode'), 'push');
  assert.equal(h.btn.getAttribute('aria-pressed'), 'true');
  assert.equal(h.toasts.length, 1, 'automatic recovery is quiet');
});

test('init lights the bell only after the first subscription registration succeeds', async (t) => {
  const pending = Promise.withResolvers();
  const h = pushHarness(t, { current: makeSub('existing'), post: () => pending.promise });
  const init = h.ctrl.init();
  await tick();
  assert.equal(h.posts.length, 1);
  assert.equal(h.btn.getAttribute('data-notify-mode'), null);
  pending.resolve({ ok: true, data: { client_id: 'device', endpoint: h.lookups[0].endpoint } });
  assert.deepEqual(await init, { ok: true, mode: 'push' });
  assert.equal(h.btn.getAttribute('aria-pressed'), 'true');
  assert.deepEqual(h.toasts, []);
});

test('foreground wake sends the last registered endpoint on rotation and unlights on revocation', async (t) => {
  const first = makeSub('first');
  const rotated = makeSub('rotated');
  const h = pushHarness(t, { current: first });
  await h.ctrl.init();
  h.timers.advance(wakeInterval);
  h.setSub(rotated);
  h.doc.visibilityState = 'hidden';
  h.doc.dispatch('visibilitychange');
  await tick();
  assert.deepEqual(h.lookups, [first]);
  h.doc.visibilityState = 'visible';
  h.doc.dispatch('visibilitychange');
  h.win.dispatch('online');
  await tick();
  assert.deepEqual(h.lookups, [first, rotated]);
  assert.deepEqual(h.posts.at(-1), ['/api/push/sub', { sub: rotated.toJSON(), previous_endpoint: first.endpoint }]);
  assert.equal(h.btn.getAttribute('data-notify-mode'), 'push');
  assert.deepEqual(h.toasts, []);

  h.setSub(null);
  h.timers.advance(wakeInterval - 1);
  h.win.dispatch('online');
  await tick();
  assert.equal(h.lookups.length, 2, 'wake checks are throttled');
  h.timers.advance(1);
  h.doc.dispatch('visibilitychange');
  await tick();
  assert.equal(h.lookups.at(-1), null);
  assert.equal(h.ctrl.mode, null);
  assert.equal(h.btn.getAttribute('aria-pressed'), 'false');
  assert.equal(h.btn.getAttribute('data-notify-mode'), null);
  assert.match(h.toasts.at(-1), /后台推送订阅已被撤销.*重新开启/);
  assert.equal(h.posts.length, 2, 'revocation does not post a replacement');
});

test('failed rotation unlights the bell and the retry retains the old endpoint until the server accepts', async (t) => {
  const first = makeSub('first');
  const rotated = makeSub('rotated');
  let status = 200;
  const h = pushHarness(t, { current: first, post: () => ({ ok: status === 200, status }) });
  await h.ctrl.init();
  h.setSub(rotated);
  status = 503;
  h.win.dispatch('online');
  await tick();
  const rotation = ['/api/push/sub', { sub: rotated.toJSON(), previous_endpoint: first.endpoint }];
  assert.deepEqual(h.posts.at(-1), rotation);
  assert.equal(h.ctrl.mode, null);
  assert.match(h.toasts.at(-1), /后台推送同步失败.*503/);

  status = 200;
  h.timers.advance(wakeInterval);
  h.win.dispatch('online');
  await tick();
  assert.deepEqual(h.posts.at(-1), rotation);
  assert.equal(h.ctrl.mode, 'push');
  h.timers.advance(wakeInterval);
  h.win.dispatch('online');
  await tick();
  assert.deepEqual(h.posts.at(-1), ['/api/push/sub', { sub: rotated.toJSON() }]);
});

test('turning off waits for ongoing rotation before removing the current subscription', async (t) => {
  const first = makeSub('first');
  const rotated = makeSub('rotated');
  const rotation = Promise.withResolvers();
  const h = pushHarness(t, { current: first, post: (_path, body) => body.previous_endpoint ? rotation.promise : { ok: true } });
  await h.ctrl.init();
  h.setSub(rotated);
  h.win.dispatch('online');
  await tick();
  let unsubscribed = false;
  rotated.unsubscribe = async () => { unsubscribed = true; return true; };
  const disabling = h.ctrl.toggle();
  await tick();
  assert.equal(h.posts.length, 2, 'rotation must settle before sending removal');
  assert.equal(unsubscribed, false);
  rotation.resolve({ ok: true });
  assert.equal(await disabling, false);
  assert.deepEqual(h.posts.at(-1), ['/api/push/sub', { sub: rotated.toJSON(), remove: true }]);
  assert.equal(unsubscribed, true);
  assert.equal(h.ctrl.mode, null);
  h.timers.advance(wakeInterval);
  h.win.dispatch('online');
  await tick();
  assert.equal(h.posts.length, 3, 'wake must not register a deliberately disabled device');
});

test('iOS toggle requests permission synchronously before subscription lookup and tests only this device', async (t) => {
  const h = pushHarness(t, { initialPermission: 'default' });
  await h.ctrl.init();
  const calls = [];
  const permission = Promise.withResolvers();
  h.win.Notification.requestPermission = () => { calls.push('permission'); return permission.promise; };
  h.pushManager.getSubscription = async () => { calls.push('lookup'); return null; };
  const enabling = h.ctrl.toggle();
  assert.deepEqual(calls, ['permission']);
  permission.resolve('granted');
  assert.equal(await enabling, true);
  assert.deepEqual(calls, ['permission', 'lookup']);
  const sub = makeSub('new');
  assert.deepEqual(h.posts, [
    ['/api/push/sub', { sub: sub.toJSON() }],
    ['/api/push/test', { endpoint: sub.endpoint }],
  ]);
  assert.match(h.toasts.at(-1), /测试通知已发送/);
});

test('device test uses returned client ID, warns on partial or payload failure, and preserves registration', async (t) => {
  for (const { reply, warning } of [
    { reply: { ok: true, data: { ok: true, partial: true, errors: ['APNs rejected'] } }, warning: /部分失败.*APNs rejected/ },
    { reply: { ok: true, data: { ok: false, detail: 'device not accepted' } }, warning: /测试推送失败.*device not accepted/ },
    { reply: { ok: false, data: { ok: true }, error: 'network unavailable' }, warning: /测试推送失败.*network unavailable/ },
  ]) {
    const h = pushHarness(t, { post: (path) => path === '/api/push/test' ? reply : { ok: true, data: { client_id: 'device' } } });
    await h.ctrl.init();
    assert.equal(await h.ctrl.toggle(), true);
    assert.deepEqual(h.posts.at(-1), ['/api/push/test', { endpoint: makeSub('new').endpoint, client_id: 'device' }]);
    assert.match(h.toasts.at(-1), warning);
    assert.equal(h.ctrl.mode, 'push');
  }
});

test('macOS Workspace.app (Tauri shell without PushManager) enables live SSE notifications, sends minimal options, and restores after reload', async () => {
  const { doc, btn } = makeButton();
  const storage = createFakeStorage();
  const timers = createFakeTimers();
  const streams = [];
  const posts = [];
  const toasts = [];
  const clicks = [];
  const tauriNotifies = [];
  let focused = 0;

  // Simulate Tauri's async startup race: Notification.permission starts as 'default' even when OS permission is granted.
  const { FakeNotification, created } = makeFakeNotificationClass({ initialPermission: 'default', requestResult: 'granted' });
  let tauriGranted = false;
  const win = {
    isSecureContext: true,
    document: doc,
    Notification: FakeNotification,
    __TAURI_INTERNALS__: {
      invoke: async (cmd) => {
        if (cmd === 'plugin:notification|is_permission_granted') return tauriGranted;
        tauriNotifies.push(cmd);
        return null;
      },
    },
    navigator: { userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X)' },
    focus() { focused += 1; },
    addEventListener() {},
    removeEventListener() {},
  };
  const api = {
    async postJson(path, body) {
      posts.push([path, body]);
      if (path === '/api/push/test' && body?.mode === 'live') {
        streams.at(-1)?.emit('message', {
          lastEventId: '1',
          data: JSON.stringify({ type: 'notification', id: 'test-1', title: '工作台', body: '这是一条测试通知', source: 'test' }),
        });
        return { ok: true, status: 200, data: { ok: true, sent: 1, mode: 'live' } };
      }
      return { ok: true, status: 200, data: { ok: true } };
    },
  };
  const watchFactory = (url) => {
    const es = createFakeEventSource(url);
    streams.push(es);
    queueMicrotask(() => es.emit('watch_sync', { lastEventId: '0', data: JSON.stringify({ kind: 'watch_sync' }) }));
    return es;
  };

  const ctrl = createPushController({
    api, window: win, button: btn, storage, watchFactory,
    notify: (msg) => toasts.push(msg),
    onNotificationClick: (p) => clicks.push(p),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
  });

  const initRes = await ctrl.init();
  assert.deepEqual(initRes, { ok: true, mode: null });
  assert.equal(btn.hidden, false);
  assert.equal(btn.textContent, '🔕');

  // Enable live mode: requests permission, opens /api/push/events, posts mode='live' test, shows notification.
  tauriGranted = true;
  assert.equal(await ctrl.toggle(), true);
  assert.equal(ctrl.mode, 'live');
  assert.equal(btn.textContent, '🔔');
  assert.equal(btn.getAttribute('data-notify-mode'), 'live');
  assert.equal(streams.length, 1);
  assert.equal(streams[0].url, LIVE_EVENTS_URL);
  assert.equal(created.length, 1);
  assert.equal(created[0].title, '工作台');
  // Tauri shell omits relative icon/tag so native notification plugin receives clean { body }.
  assert.deepEqual(created[0].options, { body: '这是一条测试通知' });
  assert.match(toasts.at(-1), /桌面在线通知已开启/);
  assert.ok(posts.some(([p, b]) => p === '/api/push/test' && b?.mode === 'live'));
  assert.ok(posts.some(([p, b]) => p === '/api/push/ack' && b?.id === 'test-1' && b?.shown === true));

  // Duplicate event ID is ignored; new bell event fires and click focuses window.
  streams[0].emit('message', {
    lastEventId: '1',
    data: JSON.stringify({ type: 'notification', id: 'test-1', title: 'dup', body: 'dup' }),
  });
  assert.equal(created.length, 1);
  streams[0].emit('message', {
    lastEventId: '2',
    data: JSON.stringify({ type: 'notification', id: 'bell-2', title: 'LoRA · 等待批准', body: '继续训练' }),
  });
  assert.equal(created.length, 2);
  created[1].onclick?.();
  assert.equal(focused, 1);
  assert.equal(created[1].closed, true);
  assert.equal(clicks.length, 1);

  const prefix = 'p'.repeat(70);
  const longId = `${prefix}-one`;
  for (const [index, id] of [` ${longId} `, `${prefix}-two`, longId].entries()) {
    streams[0].emit('message', {
      lastEventId: String(3 + index), data: JSON.stringify({ type: 'notification', id, title: id }),
    });
  }
  assert.equal(created.length, 4, 'long IDs only deduplicate on an actual normalized match');
  assert.deepEqual(posts.filter(([path]) => path === '/api/push/ack').slice(-2), [
    ['/api/push/ack', { id: longId, shown: true }],
    ['/api/push/ack', { id: `${prefix}-two`, shown: true }],
  ]);

  ctrl.dispose();
  assert.equal(streams[0].closed, true);

  // Reloading Workspace.app with permission still starting at 'default' resolves via Tauri IPC and auto-reconnects!
  const { FakeNotification: ReloadNotif } = makeFakeNotificationClass({ initialPermission: 'default' });
  win.Notification = ReloadNotif;
  const ctrl2 = createPushController({
    api, window: win, button: btn, storage, watchFactory,
    notify: (msg) => toasts.push(msg),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
  });
  const initRes2 = await ctrl2.init();
  assert.deepEqual(initRes2, { ok: true, mode: 'live' });
  assert.equal(btn.textContent, '🔔');
  assert.equal(streams.length, 2);

  // Toggling off closes stream and clears persisted flag.
  assert.equal(await ctrl2.toggle(), false);
  assert.equal(ctrl2.mode, null);
  assert.equal(btn.textContent, '🔕');
  assert.equal(streams[1].closed, true);
  assert.equal(storage.getItem('ws:live-notify'), null);
  ctrl2.dispose();
});

test('desktop Chromium/Brave without reachable push service degrades automatically from Web Push to live SSE notifications', async () => {
  const { doc, btn } = makeButton();
  const storage = createFakeStorage();
  const timers = createFakeTimers();
  const streams = [];
  const toasts = [];
  const { FakeNotification, created } = makeFakeNotificationClass({ initialPermission: 'default', requestResult: 'granted' });

  const registration = {
    pushManager: {
      async getSubscription() { return null; },
      async subscribe() { throw new Error('Registration failed - push service error'); },
    },
  };
  const win = {
    isSecureContext: true,
    document: doc,
    Notification: FakeNotification,
    PushManager: function PushManager() {},
    navigator: {
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0',
      serviceWorker: { async register() { return registration; } },
    },
    addEventListener() {},
    removeEventListener() {},
  };
  const api = {
    async getJson(path) {
      if (path === '/api/push/key') return { ok: true, status: 200, data: { key: 'BElFakeKey0123456789ABCDEF' } };
      return { ok: false, status: 404 };
    },
    async postJson(path, body) {
      if (path === '/api/push/test' && body?.mode === 'live') {
        streams.at(-1)?.emit('message', {
          lastEventId: '1',
          data: JSON.stringify({ type: 'notification', id: 'linux-1', title: '工作台', body: '测试' }),
        });
        return { ok: true, status: 200, data: { ok: true, sent: 1, mode: 'live' } };
      }
      return { ok: true, status: 200, data: { ok: true } };
    },
  };
  const watchFactory = (url) => {
    const es = createFakeEventSource(url);
    streams.push(es);
    queueMicrotask(() => es.emit('watch_sync', { lastEventId: '0', data: JSON.stringify({ kind: 'watch_sync' }) }));
    return es;
  };

  const ctrl = createPushController({
    api, window: win, button: btn, storage, watchFactory,
    notify: (msg) => toasts.push(msg),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
  });
  await ctrl.init();
  assert.equal(btn.hidden, false);
  assert.equal(await ctrl.toggle(), true);
  assert.equal(ctrl.mode, 'live');
  assert.equal(created.length, 1);
  // Desktop browser receives full { body, tag, icon }.
  assert.equal(created[0].options.icon, '/static/icon-192.png');
  assert.equal(created[0].options.tag, 'workspace-bell');
  assert.match(toasts.at(-1), /不支持后台推送/);

  // Simulate server reload closing SSE (readyState=2): capped doubling backoff reconnects automatically.
  streams[0].readyState = 2;
  streams[0].emit('error', {});
  assert.equal(streams.length, 1);
  timers.advance(2000);
  await tick();
  assert.equal(streams.length, 2);
  ctrl.dispose();
});

test('denied permission copy matches platform (Windows/Linux desktop vs Tauri macOS vs iOS)', async () => {
  const cases = [
    { ua: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', tauri: false, expected: /浏览器站点设置/ },
    { ua: 'Mozilla/5.0 (Macintosh; Intel Mac OS X)', tauri: true, expected: /系统设置 → 通知/ },
    { ua: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', tauri: false, expected: /iOS 设置/ },
  ];
  for (const c of cases) {
    const { doc, btn } = makeButton();
    const toasts = [];
    const { FakeNotification } = makeFakeNotificationClass({ initialPermission: 'default', requestResult: 'denied' });
    const win = {
      isSecureContext: true,
      document: doc,
      Notification: FakeNotification,
      ...(c.tauri ? { __TAURI_INTERNALS__: { invoke: async () => false } } : {}),
      navigator: { userAgent: c.ua },
      addEventListener() {},
      removeEventListener() {},
    };
    const ctrl = createPushController({ api: { postJson: async () => ({ ok: true }) }, window: win, button: btn, notify: (m) => toasts.push(m) });
    await ctrl.init();
    assert.equal(await ctrl.toggle(), false);
    assert.match(toasts.at(-1), c.expected);
    ctrl.dispose();
  }
});

test('worker acknowledges the actual endpoint only after displaying the push', async () => {
  const id = 'a'.repeat(64);
  const sub = makeSub('ack');
  const shown = Promise.withResolvers();
  const started = Promise.withResolvers();
  const effects = [];
  const dispatch = workerHarness({
    async showNotification() { started.resolve(); await shown.promise; effects.push('shown'); },
    pushManager: { async getSubscription() { effects.push('lookup'); return sub; } },
    async fetch(path, init) { effects.push([path, init.method, init.credentials, JSON.parse(init.body)]); },
  });
  const delivery = dispatch('push', { data: { json: () => ({ id: `${id}extra` }) } });
  await started.promise;
  assert.deepEqual(effects, []);
  shown.resolve();
  await delivery;
  assert.deepEqual(effects, [
    'shown', 'lookup', ['/api/push/ack', 'POST', 'include', { id, shown: true, endpoint: sub.endpoint }],
  ]);
});

test('worker keeps acknowledgement errors when endpoint lookup fails', async () => {
  const posts = [];
  const dispatch = workerHarness({
    async showNotification() { throw new Error('permission revoked'); },
    pushManager: { async getSubscription() { throw new Error('no subscription access'); } },
    async fetch(path, init) { posts.push([path, JSON.parse(init.body)]); },
  });
  await dispatch('push', { data: { json: () => ({ id: 'push-1' }) } });
  assert.deepEqual(posts, [['/api/push/ack', { id: 'push-1', shown: false, err: 'permission revoked' }]]);
});

test('worker reports the previous endpoint on rotation and retries a failed registration once', async () => {
  const oldSubscription = makeSub('old');
  const newSubscription = makeSub('rotated');
  const posts = [];
  const dispatch = workerHarness({
    pushManager: { getSubscription: assert.fail, subscribe: assert.fail },
    async fetch(path, init) {
      posts.push([path, init.method, init.credentials, JSON.parse(init.body)]);
      return { ok: posts.length === 2 };
    },
  });
  await dispatch('pushsubscriptionchange', { oldSubscription, newSubscription });
  const expected = ['/api/push/sub', 'POST', 'include', {
    sub: newSubscription.toJSON(), previous_endpoint: oldSubscription.endpoint,
  }];
  assert.deepEqual(posts, [expected, expected]);
});

test('worker re-subscribes with the server VAPID key when the replacement and current subscription are missing', async () => {
  const oldSubscription = makeSub('old');
  const healed = makeSub('healed');
  const steps = [];
  const dispatch = workerHarness({
    pushManager: {
      async getSubscription() { steps.push('lookup'); return null; },
      async subscribe(options) { steps.push(['subscribe', options]); return healed; },
    },
    async fetch(path, init) {
      if (path === '/api/push/key') {
        steps.push([path, init]);
        return Response.json({ key: '-_8' });
      }
      steps.push([path, init.method, init.credentials, JSON.parse(init.body)]);
      return { ok: true };
    },
  });
  await dispatch('pushsubscriptionchange', { oldSubscription, newSubscription: null });
  assert.deepEqual(steps, [
    'lookup', ['/api/push/key', { credentials: 'include', cache: 'no-store' }],
    ['subscribe', { userVisibleOnly: true, applicationServerKey: Uint8Array.of(251, 255) }],
    ['/api/push/sub', 'POST', 'include', { sub: healed.toJSON(), previous_endpoint: oldSubscription.endpoint }],
  ]);
});
