import assert from 'node:assert/strict';
import test from 'node:test';
import { mountServiceAlerts } from '../alerts/center.js';
import { createAlertsController } from '../alerts/controller.js';
import { alertBadge, sortAlerts } from '../alerts/model.js';
import { createWorkspaceShell } from '../entries/main-entry.js';
import { installNotificationHandlers } from '../entries/worker-entry.js';
import { createApiClient } from '../shared/api.js';
import { createFakeDocument, createFakeEventSource, createFakeTimers, createFakeWebSocket, createFakeWindow, jsonResponse, tick } from './helpers/fake-dom.mjs';

const now = 1_734_567_890_000;
const alert = (id, fields = {}) => ({
  id, source: 'web-bridge', severity: 'warning', title: id, detail: '需要检查服务',
  since: now / 1000 - 125, last_seen: now / 1000, resolved_at: null, acked_at: null,
  action: { kind: 'panel', tab: 'gw', label: '去重新登录' }, ...fields,
});
const sample = (active = [], history = []) => ({
  active, history, counts: { critical: 0, warning: 0 }, generated_at: now / 1000,
});

function shellDom(doc) {
  const root = doc.register('workspace-root');
  const trigger = doc.createElement('button');
  trigger.id = 'service-alert-trigger';
  trigger.hidden = true;
  trigger.setAttribute('aria-expanded', 'false');
  const count = doc.createElement('span');
  count.setAttribute('data-alert-count', '');
  trigger.appendChild(count);
  root.appendChild(trigger);
  return { trigger, count };
}

function setup(t, { visible = true, reply = () => jsonResponse(sample()) } = {}) {
  const timers = createFakeTimers({ startMs: now });
  const doc = createFakeDocument({ visibilityState: visible ? 'visible' : 'hidden' });
  const win = createFakeWindow({ document: doc });
  const calls = [];
  const notices = [];
  const tabs = [];
  const api = createApiClient({ fetchImpl: (path, init) => {
    calls.push([path, init]);
    return reply(path, init);
  } });
  const { trigger, count } = shellDom(doc);
  const cleanup = [];
  const center = mountServiceAlerts({
    trigger, document: doc, window: win, api,
    listen(target, type, fn, opts) {
      target.addEventListener(type, fn, opts);
      cleanup.push(() => target.removeEventListener(type, fn, opts));
    },
    position: () => {}, openPanel: (tab) => { tabs.push(tab); return true; }, notify: (text) => notices.push(text),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout, now: () => timers.now,
  });
  t.after(() => { for (const fn of cleanup) fn(); center.dispose(); });
  return { timers, doc, win, calls, notices, tabs, trigger, count, menu: doc.getElementById('service-alert-center') };
}

test('badge is neutral for no alerts, amber for warnings, red for any critical even after acknowledgement', () => {
  assert.deepEqual(alertBadge([]), { count: 0, severity: 'neutral', acknowledged: 0 });
  assert.deepEqual(alertBadge([alert('w')]), { count: 1, severity: 'warning', acknowledged: 0 });
  const critical = alert('c', { severity: 'critical', acked_at: now / 1000 });
  assert.deepEqual(alertBadge([critical, alert('w')]), { count: 2, severity: 'critical', acknowledged: 1 });
  assert.deepEqual(alertBadge([critical]), { count: 1, severity: 'critical', acknowledged: 1 });
});

test('sort active by severity and newest onset, and history by newest recovery without mutation', () => {
  const rows = [alert('w', { since: 50, resolved_at: 70 }), alert('old', { severity: 'critical', since: 10, resolved_at: 80 }),
    alert('new', { severity: 'critical', since: 30, resolved_at: 60 })];
  assert.deepEqual(sortAlerts(rows).map(({ id }) => id), ['new', 'old', 'w']);
  assert.deepEqual(sortAlerts(rows, true).map(({ id }) => id), ['old', 'w', 'new']);
  assert.deepEqual(rows.map(({ id }) => id), ['w', 'old', 'new']);
});

test('history starts folded on each open, remains open across polls, and has no mutation buttons', async (t) => {
  const solved = alert('restored', { resolved_at: now / 1000 - 120 });
  const h = setup(t, { reply: () => jsonResponse(sample([], [solved])) });
  await tick();
  assert.equal(h.trigger.dataset.severity, 'neutral');
  assert.equal(h.count.hidden, true);
  h.trigger.click();
  assert.match(h.menu.textContent, /当前没有服务通知/);
  const history = h.menu.querySelector('details');
  assert.equal(history.hidden, false);
  assert.equal(history.open, false);
  assert.match(history.textContent, /最近已恢复 · 1.*2分钟前恢复/);
  assert.equal(history.querySelectorAll('button').length, 0);
  history.open = true;
  h.timers.advance(30_000);
  await tick();
  assert.equal(history.open, true);
  h.doc.dispatch('keydown', { key: 'Escape' });
  assert.equal(h.menu.hidden, true);
  assert.equal(h.doc.activeElement, h.trigger);
  h.trigger.click();
  assert.equal(history.open, false);
});

test('known panel action uses action.tab without writing, and closes the popup', async (t) => {
  const service = alert('login', { severity: 'critical' });
  const h = setup(t, { reply: () => jsonResponse(sample([service])) });
  await tick();
  h.trigger.click();
  assert.equal(h.trigger.dataset.severity, 'critical');
  assert.equal(h.count.textContent, '1');
  assert.match(h.menu.textContent, /2分钟前出现/);
  h.menu.querySelector('[data-alert-control="panel"]').click();
  assert.deepEqual(h.tabs, ['gw']);
  assert.equal(h.menu.hidden, true);
  assert.deepEqual(h.calls.map(([path, init]) => [path, init.method]), [['/api/alerts', 'GET'], ['/api/alerts', 'GET']]);
});

test('daemon alert with null action renders without a panel button and remains acknowledgeable', async (t) => {
  const daemon = alert('daemon:overleaf-mcp:status', {
    source: 'Overleaf MCP', severity: 'critical', title: 'Overleaf 会话已过期', action: null,
  });
  let acked = false;
  const h = setup(t, { reply: (path) => {
    if (path === '/api/alerts/ack') { acked = true; return jsonResponse({ ok: true }); }
    return jsonResponse(sample([{ ...daemon, acked_at: acked ? now / 1000 : null }]));
  } });
  await tick();
  h.trigger.click();
  assert.equal(h.menu.querySelector('[data-alert-control="panel"]'), null);
  const ack = h.menu.querySelector('[data-alert-control="ack"]');
  assert.ok(ack);
  ack.click();
  await tick();
  assert.equal(acked, true);
  assert.equal(h.menu.querySelector('[data-alert-control="ack"]'), null);
});

test('opening the panel reads immediately to show a just-raised alert and shares an in-flight poll', async (t) => {
  let active = [];
  let pending = null;
  const h = setup(t, { reply: () => pending ? new Promise((resolve) => { pending = resolve; }) : jsonResponse(sample(active)) });
  await tick();
  active = [alert('fresh', { severity: 'critical', title: '刚出现的告警' })];
  h.trigger.click();
  assert.match(h.menu.textContent, /当前没有服务通知/, 'cached state paints first');
  await tick();
  assert.match(h.menu.textContent, /刚出现的告警/);
  assert.equal(h.calls.length, 2);
  h.doc.dispatch('keydown', { key: 'Escape' });
  pending = true;
  h.win.dispatch('focus');
  h.trigger.click();
  assert.equal(h.calls.length, 3, 'open during a poll joins it');
  pending(jsonResponse(sample(active)));
  await tick();
});

test('ack failure stays retryable; successful ack remains red and counted but dimmed', async (t) => {
  let posts = 0;
  const service = alert('login', { severity: 'critical' });
  const h = setup(t, { reply: (path) => {
    if (path === '/api/alerts/ack') return ++posts === 1 ? jsonResponse({ ok: false }, 409) : jsonResponse({ ok: true });
    return jsonResponse(sample([{ ...service, acked_at: posts > 1 ? now / 1000 : null }]));
  } });
  await tick();
  h.trigger.click();
  const ack = h.menu.querySelector('[data-alert-control="ack"]');
  ack.click();
  ack.click();
  await tick();
  assert.equal(posts, 1);
  assert.equal(ack.disabled, false);
  assert.match(h.notices[0], /未能确认/);
  assert.equal(h.trigger.classList.contains('svc-alert-acknowledged'), false);
  ack.click();
  await tick();
  assert.equal(posts, 2);
  assert.equal(h.trigger.dataset.severity, 'critical');
  assert.equal(h.count.textContent, '1');
  assert.equal(h.trigger.classList.contains('svc-alert-acknowledged'), true);
  assert.equal(h.menu.querySelector('[data-alert-control="ack"]'), null);
  assert.equal(h.menu.querySelector('.svc-alert-row').classList.contains('svc-alert-acknowledged'), true);
  const body = JSON.stringify({ id: 'login', since: service.since });
  assert.deepEqual(h.calls.map(([path, init]) => [path, init.method, init.body]), [
    ['/api/alerts', 'GET', undefined], ['/api/alerts', 'GET', undefined], ['/api/alerts/ack', 'POST', body],
    ['/api/alerts/ack', 'POST', body], ['/api/alerts', 'GET', undefined],
  ]);
});

test('a stale-round ack does not mark the visible incident and the read-back shows the new round', async (t) => {
  const old = alert('login', { severity: 'critical' });
  const raised = { ...old, since: old.since + 1 }; // Both incidents still format as “2分钟前”.
  let acked = false;
  const h = setup(t, { reply: (path, init) => {
    if (path === '/api/alerts/ack') {
      acked = true;
      return jsonResponse(JSON.parse(init.body).since === old.since ? { ok: true, stale: true } : { ok: true });
    }
    return jsonResponse(sample([acked ? raised : old]));
  } });
  await tick();
  h.trigger.click();
  await tick();
  h.menu.querySelector('[data-alert-control="ack"]').click();
  await tick();
  assert.equal(h.calls.at(-2)[1].body, JSON.stringify({ id: 'login', since: old.since }));
  assert.equal(h.calls.at(-1)[0], '/api/alerts');
  assert.equal(h.trigger.classList.contains('svc-alert-acknowledged'), false);
  const freshAck = h.menu.querySelector('[data-alert-control="ack"]');
  assert.ok(freshAck, 'new round can still be acknowledged');
  freshAck.click();
  await tick();
  assert.equal(h.calls.at(-2)[1].body, JSON.stringify({ id: 'login', since: raised.since }));
  assert.deepEqual(h.notices, ['严重服务告警：login'], 'the new round toasts; the stale ack is not a failure');
});

test('ack wins over a pre-ack GET; a failed read-back keeps last known count and acknowledgement', async (t) => {
  let reads = 0;
  let oldResponse;
  const service = alert('login', { severity: 'critical' });
  const h = setup(t, { reply: (path) => {
    if (path === '/api/alerts/ack') return jsonResponse({ ok: true });
    if (++reads === 1) return jsonResponse(sample([service]));
    if (reads === 2) return new Promise((resolve) => { oldResponse = resolve; });
    return jsonResponse({}, 503);
  } });
  await tick();
  h.win.dispatch('focus');
  h.trigger.click();
  h.menu.querySelector('[data-alert-control="ack"]').click();
  await tick();
  assert.equal(h.calls[1][1].signal.aborted, true);
  oldResponse(jsonResponse(sample([service])));
  await tick();
  assert.equal(reads, 3);
  assert.equal(h.count.textContent, '1');
  assert.match(h.menu.querySelector('.svc-alert-status').textContent, /上次结果/);
  assert.equal(h.trigger.classList.contains('svc-alert-acknowledged'), true);
});

test('poll only while visible, immediately on focus/show, doubles on failure, caps and resets after success', async (t) => {
  let good = false;
  const h = setup(t, { visible: false, reply: () => good ? jsonResponse(sample()) : jsonResponse({}, 503) });
  h.timers.advance(900_000);
  assert.equal(h.calls.length, 0);
  h.doc.visibilityState = 'visible';
  h.doc.dispatch('visibilitychange');
  h.win.dispatch('focus');
  await tick();
  assert.equal(h.calls.length, 1, 'focus during a GET coalesces');
  for (const [index, delay] of [60_000, 120_000, 240_000, 240_000].entries()) {
    h.timers.advance(delay - 1);
    assert.equal(h.calls.length, index + 1);
    h.timers.advance(1);
    await tick();
    assert.equal(h.calls.length, index + 2);
  }
  good = true;
  h.win.dispatch('focus');
  await tick();
  assert.equal(h.calls.length, 6);
  h.timers.advance(29_999);
  assert.equal(h.calls.length, 6);
  h.timers.advance(1);
  await tick();
  assert.equal(h.calls.length, 7);
  h.doc.visibilityState = 'hidden';
  h.doc.dispatch('visibilitychange');
  h.win.dispatch('focus');
  h.timers.advance(900_000);
  assert.equal(h.calls.length, 7);
  h.doc.visibilityState = 'visible';
  h.doc.dispatch('visibilitychange');
  await tick();
  assert.equal(h.calls.length, 8);
});

test('only newly observed critical incidences toast; first snapshot, warnings and unchanged critical do not', async (t) => {
  const prior = alert('original', { severity: 'critical' });
  const next = alert('new', { severity: 'critical' });
  let active = [prior];
  const h = setup(t, { reply: () => jsonResponse(sample(active)) });
  const focus = async () => { h.win.dispatch('focus'); await tick(); };
  await tick();
  assert.deepEqual(h.notices, []);
  active = [prior, alert('warning')];
  await focus();
  assert.deepEqual(h.notices, []);
  active = [prior, next];
  await focus();
  assert.equal(h.notices.length, 1);
  assert.match(h.notices[0], /严重服务告警：new/);
  await focus();
  assert.equal(h.notices.length, 1);
  active = [{ ...next, since: next.since + 10 }];
  await focus();
  assert.equal(h.notices.length, 2);
});

test('invalid response is not read as empty and dispose aborts the poll without publishing', async () => {
  let call = 0;
  let request;
  const states = [];
  const fake = createFakeTimers();
  const api = createApiClient({ fetchImpl: (_path, init) => {
    request = init;
    if (++call === 1) return jsonResponse(sample([alert('visible')]));
    if (call === 2) return jsonResponse({ active: [null], history: [] });
    return new Promise(() => {});
  } });
  const ctl = createAlertsController({ api, isVisible: () => true, onState: (s) => states.push(s), onCritical: assert.fail,
    setTimer: fake.setTimeout, clearTimer: fake.clearTimeout });
  await ctl.refresh();
  await ctl.refresh();
  assert.equal(states.length, 2);
  assert.equal(states[1].stale, true);
  assert.equal(states[1].active[0].id, 'visible');
  const pending = ctl.refresh();
  ctl.dispose();
  assert.equal(request.signal.aborted, true);
  await pending;
  fake.advance(900_000);
  assert.equal(call, 3);
  assert.equal(states.length, 2);
});

test('live notice clicks route only service notices to the center and keep session tmux refresh', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const { trigger } = shellDom(doc);
  doc.register('control-panel-pane');
  doc.register('winstrip');
  doc.register('push-toggle', 'button');
  win.isSecureContext = true;
  const notices = [];
  win.Notification = function Notification() { notices.push(this); };
  win.Notification.permission = 'granted';
  win.localStorage.setItem('ws:live-notify', '1');
  const worker = new EventTarget();
  win.navigator.serviceWorker = worker;
  let source;
  let tmux = 0;
  const shell = await createWorkspaceShell({
    document: doc, window: win, capabilities: { bundles: ['control-panel', 'notifications'] }, renderers: {},
    moduleLoader: async () => ({}), viewLoader: async () => ({
      mountControlPanel: () => ({ root: doc.createElement('div'), dispose() {} }),
    }), socketFactory: createFakeWebSocket,
    watchFactory: (url) => {
      const stream = createFakeEventSource(url);
      if (url === '/api/push/events') source = stream;
      return stream;
    },
    api: createApiClient({ fetchImpl: (path) => {
      if (path === '/api/tmux/windows') { tmux++; return jsonResponse({ ok: true, ws: [] }); }
      return jsonResponse(path === '/api/alerts' ? sample() : {});
    } }),
  });
  t.after(() => shell.dispose());
  for (let i = 0; i < 20 && (!source || trigger.hidden); i++) await tick();
  assert.ok(source && !trigger.hidden, 'both optional modules mounted');
  function receive(id, kind) {
    source.emit('message', { lastEventId: String(id), data: JSON.stringify({ type: 'notification', id, source: kind }) });
    notices.at(-1).onclick();
  }
  const baseline = tmux;
  receive(1, 'service');
  assert.equal(trigger.getAttribute('aria-expanded'), 'true');
  assert.equal(tmux, baseline, 'service click does not kick tmux');
  doc.dispatch('keydown', { key: 'Escape' });
  receive(2, 'session');
  assert.equal(trigger.getAttribute('aria-expanded'), 'false');
  assert.equal(tmux, baseline + 1);
  worker.dispatchEvent(new MessageEvent('message', { data: { type: 'notification_click', source: 'service', passive: true } }));
  assert.equal(trigger.getAttribute('aria-expanded'), 'true');
});

test('worker keeps service intent for a main client or opens a passive main page instead of a detached one', async () => {
  const home = 'https://workspace.example.test/';
  const listeners = new Map();
  const messages = [];
  let shown;
  let clients = [
    { id: 'main', url: home, visibilityState: 'hidden', postMessage: (message) => messages.push(message), focus() {} },
    { id: 'pop', url: `${home}?win=svc`, visibilityState: 'visible', focus: assert.fail },
  ];
  const scope = {
    addEventListener: (name, fn) => listeners.set(name, fn),
    registration: { scope: home, showNotification: (_title, options) => { shown = options; } },
    clients: { matchAll: async () => clients, openWindow: (url) => messages.push(url) },
  };
  installNotificationHandlers(scope);
  const event = (name, props) => new Promise((resolve) => listeners.get(name)({ ...props, waitUntil: resolve }));
  await event('push', { data: { json: () => ({ source: 'service', tag: 'svc:test' }) } });
  assert.equal(shown.data.source, 'service');
  await event('notificationclick', { notification: { ...shown, close() {} } });
  clients.shift();
  await event('notificationclick', { notification: { ...shown, close() {} } });
  assert.deepEqual(messages, [
    { type: 'notification_click', passive: true, source: 'service' },
    `${home}?passive=1&service-alerts=1`,
  ]);
});

test('reduced worker notifications keep service routing: data and tag, then tag alone when data fails', async () => {
  const home = 'https://workspace.example.test/';
  const listeners = new Map();
  const shown = [];
  const opened = [];
  let reject = () => false;
  const scope = {
    addEventListener: (name, fn) => listeners.set(name, fn),
    registration: { scope: home, showNotification: async (_title, options) => {
      if (reject(options)) throw new TypeError('unsupported notification option');
      shown.push(options);
    } },
    clients: { matchAll: async () => [], openWindow: (url) => opened.push(url) },
  };
  installNotificationHandlers(scope);
  const event = (name, props) => new Promise((resolve) => listeners.get(name)({ ...props, waitUntil: resolve }));
  const push = () => event('push', { data: { json: () => ({ source: 'service', tag: 'svc:k', title: 't', body: 'b' }) } });
  reject = (options) => 'icon' in options;
  await push();
  assert.deepEqual(shown.at(-1), { body: 'b', data: { source: 'service' }, tag: 'svc:k' });
  reject = (options) => 'icon' in options || 'data' in options;
  await push();
  assert.deepEqual(shown.at(-1), { body: 'b', tag: 'svc:k' });
  await event('notificationclick', { notification: { ...shown.at(-1), close() {} } });
  assert.deepEqual(opened, [`${home}?passive=1&service-alerts=1`]);
  await event('push', { data: { json: () => ({ title: 't', body: 'b', tag: 'bell:x' }) } });
  assert.deepEqual(shown.at(-1), { body: 'b' }, 'session notifications keep the existing reduced form');
});
