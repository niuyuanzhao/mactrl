import assert from 'node:assert/strict';
import test from 'node:test';
import {
  LIVE_EVENTS_URL,
  createPushController,
  liveNotificationSupported,
  notificationsSupported,
  pushSupported,
} from '../notifications/push.js';
import { createFakeDocument, createFakeEventSource, createFakeStorage, createFakeTimers, tick } from './helpers/fake-dom.mjs';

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
