import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createExplainerController, createExplainScroller } from '../explainer/panel.js';
import { resolveOptionalModules } from '../entries/app-lifecycle.js';
import { createWorkspaceShell } from '../entries/main-entry.js';

const tick = () => new Promise((resolve) => setImmediate(resolve));
const jsonResponse = (body, status = 200) => new Response(JSON.stringify(body), { status });

function createFakeEventSource(url) {
  const listeners = new Map();
  const source = {
    url,
    readyState: 0,
    closed: false,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    emit(type, payload = {}) {
      if (source.closed) return;
      if (type === 'open') source.readyState = 1;
      for (const fn of [...(listeners.get(type) ?? [])]) {
        fn({ type, ...payload });
      }
    },
    close() {
      source.closed = true;
      source.readyState = 2;
    },
    listenerCount(type) {
      return listeners.get(type)?.size ?? 0;
    },
  };
  return source;
}

function createFakeClassList() {
  const classes = new Set();
  return {
    add(name) { classes.add(name); },
    remove(name) { classes.delete(name); },
    contains(name) { return classes.has(name); },
    toggle(name, force) {
      const next = force === undefined ? !classes.has(name) : Boolean(force);
      if (next) classes.add(name);
      else classes.delete(name);
      return next;
    },
  };
}

function createFakeElement(id, extra = {}) {
  const listeners = new Map();
  const attrs = new Map();
  return {
    id,
    hidden: extra.hidden ?? false,
    textContent: '',
    value: extra.value ?? '',
    readOnly: false,
    blurred: 0,
    classList: createFakeClassList(),
    contentWindow: extra.contentWindow ?? null,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of [...(listeners.get(type) ?? [])]) fn(event);
    },
    listenerCount(type) {
      return listeners.get(type)?.size ?? 0;
    },
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.get(name) ?? null; },
    blur() { this.blurred++; },
  };
}

function createFakeDom({ visibilityState = 'visible' } = {}) {
  const elements = new Map();
  const ids = [
    ['workspace-root', {}],
    ['winstrip-trigger', {}],
    ['winstrip-menu', { hidden: true }],
    ['pvstrip-trigger', {}],
    ['pvstrip-menu', { hidden: true }],
    ['ws-status', {}],
    ['term-reclaim', { hidden: true }],
    ['term-read-mode', {}],
    ['sys-shell-toggle', {}],
    ['sys-shell-drawer', { hidden: true }],
    ['sys-shell-close', {}],
    ['terminal-main-output', {}],
    ['terminal-main-input', {}],
    ['terminal-sys-output', {}],
    ['terminal-sys-input', {}],
    ['files-path', {}],
    ['files-sort', { value: 'name' }],
    ['files-refresh', {}],
    ['preview-title', {}],
    ['preview-frame', { contentWindow: { frameTag: 'preview' } }],
    ['optional-panels', { hidden: true }],
    ['explainer-panel', { hidden: true }],
    ['control-panel-pane', { hidden: true }],
    ['voice-panel', { hidden: true }],
    ['toggle-translate', { hidden: true }],
    ['toggle-explainer', { hidden: true }],
    ['toggle-control-panel', { hidden: true }],
    ['toggle-voice', { hidden: true }],
  ];
  for (const [id, extra] of ids) elements.set(id, createFakeElement(id, extra));

  const winListeners = new Map();
  let clearedSelections = 0;
  const beacons = [];

  const doc = {
    visibilityState,
    getElementById(id) { return elements.get(id) ?? null; },
  };
  const win = {
    location: { protocol: 'http:', host: '127.0.0.1:8855', origin: 'http://127.0.0.1:8855' },
    navigator: {
      sendBeacon(url, blob) {
        beacons.push({ url, blob });
        return true;
      },
    },
    getSelection() {
      return { removeAllRanges() { clearedSelections++; } };
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, new Set());
      winListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      winListeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of [...(winListeners.get(type) ?? [])]) fn(event);
    },
    listenerCount(type) {
      return winListeners.get(type)?.size ?? 0;
    },
  };
  return { doc, win, elements, beacons, get clearedSelections() { return clearedSelections; } };
}

test('ExplainScroller follows the bottom, enters reading on an upward scroll, and stops fighting the reader', () => {
  const viewport = { scrollTop: 600, clientHeight: 400, scrollHeight: 1000 };
  const writes = [];
  const scroller = createExplainScroller({
    measureViewport: () => ({ ...viewport }),
    setScrollTop(top) {
      viewport.scrollTop = top;
      writes.push(top);
    },
  });

  // Initial mode is following: appended content pins to the new bottom.
  viewport.scrollHeight = 1240;
  assert.equal(scroller.commitAfterRender(undefined), 840);
  assert.equal(viewport.scrollTop, 840);
  // The programmatic write's own scroll event is not mistaken for the user.
  assert.equal(scroller.onUserScroll(), 'following');
  assert.equal(writes.length, 1);

  // A small upward drift (<= 24px) keeps following; a larger upward scroll enters reading.
  viewport.scrollTop = 820;
  assert.equal(scroller.onUserScroll(), 'following');
  viewport.scrollTop = 500;
  assert.equal(scroller.onUserScroll(), 'reading');
  assert.equal(scroller.state.sticky, false);
  assert.equal(scroller.state.userDetached, true);

  // Streaming appends and geometry reflows must NOT fight the reader.
  viewport.scrollHeight = 1850;
  assert.equal(scroller.commitAfterRender(undefined), null);
  assert.equal(scroller.onGeometryChange(), null);
  assert.equal(viewport.scrollTop, 500);
  assert.equal(writes.length, 1);

  // Scrolling back down within 72px of the bottom resumes following; geometry growth pins again.
  viewport.scrollTop = 1400;
  assert.equal(scroller.onUserScroll(), 'following');
  viewport.scrollHeight = 2000;
  assert.equal(scroller.onGeometryChange(), 1600);
  assert.equal(viewport.scrollTop, 1600);
});

test('ExplainScroller prependKeepingAnchor preserves the visual reading anchor and validates arguments', () => {
  const viewport = { scrollTop: 220, clientHeight: 400, scrollHeight: 800 };
  let anchors = [{ id: 'turn-a', top: 20, bottom: 120 }];
  const scroller = createExplainScroller({
    measureViewport: () => ({ ...viewport }),
    setScrollTop(top) { viewport.scrollTop = top; },
    measureAnchors: () => anchors,
  });

  // A reader of older messages gets older history prepended (+350px above the anchor).
  scroller.onWheel(-40);
  scroller.prependKeepingAnchor(() => {
    viewport.scrollHeight = 1150;
    anchors = [{ id: 'older', top: -330, bottom: 0 }, { id: 'turn-a', top: 370, bottom: 470 }];
  });
  assert.equal(viewport.scrollTop, 570);
  assert.equal(scroller.state.sticky, false);

  // Without a measurable anchor the height delta is used.
  anchors = [];
  scroller.prependKeepingAnchor(() => { viewport.scrollHeight = 1250; });
  assert.equal(viewport.scrollTop, 670);

  // Invalid inputs fail closed.
  assert.throws(() => createExplainScroller({ measureViewport: 5 }), TypeError);
  assert.throws(() => createExplainScroller({ upwardDragPx: -1 }), TypeError);
  assert.throws(() => scroller.prependKeepingAnchor(800, 1150), TypeError);
});

test('ExplainerController tracks legacy explain_job snapshots by updated_at and ignores a late cancel reply after completion', async () => {
  const sources = [];
  const cancelGate = Promise.withResolvers();
  const requests = [];
  const job = (status, updatedAt) => ({ job_id: 'job-1', eid: 'main', kind: 'ask', status, stage: status, updated_at: updatedAt, cancellable: status === 'running' });
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      requests.push({ path, method: init?.method ?? 'GET', body });
      if (path === '/api/explain/ask') return jsonResponse({ ok: true, job: job('queued', 1) });
      if (path === '/api/explain/job/cancel') {
        await cancelGate.promise;
        return jsonResponse({ ok: true, job: job('canceled', 2) });
      }
      return jsonResponse({ jobs: [] });
    },
  });

  const observedStatuses = [];
  const controller = createExplainerController({
    api,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
    onStateChange(state) {
      if (state.activeJob && observedStatuses.at(-1) !== state.activeJob.status) observedStatuses.push(state.activeJob.status);
    },
  });
  sources[0].emit('open');

  controller.setDraft('Explain monads');
  const startRes = await controller.submitAsk('Explain monads');
  assert.equal(startRes.ok, true);
  assert.equal(requests[0].path, '/api/explain/ask');
  assert.equal(requests[0].body.question, 'Explain monads');
  const frame = (payload) => ({ data: JSON.stringify({ type: 'explain_job', ...payload }) });
  sources[0].emit('message', frame(job('running', 1.5)));
  assert.deepEqual(observedStatuses, ['queued', 'running']);
  assert.equal(controller.state.draft, '');

  // Initiate cancel, but before the reply the watch delivers completion.
  const lateCancel = controller.cancelActiveJob('job-1');
  await tick();
  sources[0].emit('message', frame(job('completed', 3)));
  assert.equal(controller.state.jobs[0].status, 'completed');
  assert.equal(controller.state.activeJob, null);

  // The late cancel reply carries an older updated_at: completion MUST NOT revert to canceled.
  cancelGate.resolve();
  await lateCancel;
  assert.equal(controller.state.jobs[0].status, 'completed');
  // A stale watch frame for the same job is ignored too, and completion never resurrects the draft.
  sources[0].emit('message', frame(job('running', 2.5)));
  assert.equal(controller.state.jobs[0].status, 'completed');
  assert.equal(controller.state.draft, '');
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/job/cancel'), {
    path: '/api/explain/job/cancel',
    method: 'POST',
    body: { job_id: 'job-1' },
  });
  controller.close();
});

test('ExplainerController retryTurn and switchAttempt use the legacy turn routes and surface server failures', async () => {
  const requests = [];
  let attemptStatus = 409;
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      requests.push({ path, method: init?.method ?? 'GET', body });
      if (path === '/api/explain/turn/retry') {
        return jsonResponse({ ok: true, job: { job_id: 'job-r', eid: 'main', kind: 'ask', status: 'completed', stage: 'completed', updated_at: 1 } });
      }
      if (path === '/api/explain/turn/attempt') {
        return attemptStatus === 200 ? jsonResponse({ ok: true }) : jsonResponse({ detail: 'version out of range' }, attemptStatus);
      }
      if (path.startsWith('/api/explain/session')) return jsonResponse({ events: [{ id: 'a', role: 'assistant', turn_id: 't1', active_version: 2 }], total: 1 });
      return jsonResponse({ jobs: [{ job_id: 'job-r', eid: 'main', kind: 'retry', status: 'completed', stage: 'completed', updated_at: 1 }] });
    },
  });
  const reloads = () => requests.filter((r) => r.path.startsWith('/api/explain/session')).length;

  const controller = createExplainerController({ api, connectOnInit: false });
  const retry = await controller.retryTurn('t1');
  assert.equal(retry.ok, true);
  assert.deepEqual(requests[0], { path: '/api/explain/turn/retry', method: 'POST', body: { eid: 'main', turn_id: 't1', mode: 'same_params', background: true } });
  assert.equal(controller.state.jobs[0].job_id, 'job-r');
  assert.equal(reloads(), 1, 'going back changes the stream, so it is read again when no watch is open');

  // A rejected switch surfaces the server detail and does not reload the stream.
  const conflict = await controller.switchAttempt('t1', 3);
  assert.equal(conflict.ok, false);
  assert.equal(controller.state.notice.text, 'version out of range');
  assert.equal(reloads(), 1);

  // An accepted switch reloads the authoritative stream page.
  attemptStatus = 200;
  const okSwitch = await controller.switchAttempt('t1', 2);
  assert.equal(okSwitch.ok, true);
  assert.deepEqual(requests.filter((r) => r.path === '/api/explain/turn/attempt').map((r) => r.body), [
    { eid: 'main', turn_id: 't1', version: 3 },
    { eid: 'main', turn_id: 't1', version: 2 },
  ]);
  assert.equal(controller.state.events[0].active_version, 2);

  // Invalid arguments fail before POST.
  assert.equal((await controller.switchAttempt('t1', 0)).kind, 'validation');
  assert.equal((await controller.retryTurn('')).kind, 'validation');
  controller.close();
});

test('ExplainerController handles watch_sync and bus_epoch changes via authoritative reload while preserving the draft', async () => {
  const sources = [];
  let sessionCalls = 0;
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path.startsWith('/api/explain/session')) {
        sessionCalls++;
        return jsonResponse({ events: [{ id: `a${sessionCalls}`, role: 'assistant', text: `authoritative-${sessionCalls}` }], total: 1, offset: 0 });
      }
      return jsonResponse({ jobs: [] });
    },
  });

  const controller = createExplainerController({
    api,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
  });
  await controller.refresh();
  assert.equal(sessionCalls, 1);
  controller.setDraft('Unsaved user question about Theorem 4.2');

  // 1. Server sends watch_sync (named or legacy unnamed frame) -> silent reload, draft intact.
  sources[0].emit('watch_sync', { lastEventId: '10', data: JSON.stringify({ bus_epoch: 'epoch-a', seq: 10 }) });
  await tick();
  await tick();
  assert.equal(sessionCalls, 2);
  assert.equal(controller.state.draft, 'Unsaved user question about Theorem 4.2');
  assert.equal(controller.state.events[0].text, 'authoritative-2');
  sources[0].emit('message', { data: JSON.stringify({ type: 'explain_stream_refresh', reason: 'watch_sync', bus_epoch: 'epoch-a' }) });
  await tick();
  await tick();
  assert.equal(sessionCalls, 3);

  // 2. A frame from a restarted server (new bus_epoch) reconnects from scratch with ?epoch= and reloads.
  sources[0].emit('message', { lastEventId: '1', data: JSON.stringify({ type: 'explain_job', bus_epoch: 'epoch-b', job_id: 'j', eid: 'main', status: 'running' }) });
  await tick();
  await tick();
  assert.equal(sessionCalls, 4);
  assert.equal(controller.state.draft, 'Unsaved user question about Theorem 4.2');
  assert.equal(sources.length, 2);
  assert.equal(sources[0].closed, true);
  const reconnectParams = new URLSearchParams(sources[1].url.split('?')[1] ?? '');
  assert.equal(reconnectParams.get('epoch'), 'epoch-b');
  assert.equal(reconnectParams.get('after'), null);

  controller.close();
  assert.equal(sources[1].closed, true);
});

test('resolveOptionalModules maps enabled bundles strictly and returns empty when disabled', () => {
  assert.deepEqual(resolveOptionalModules(null), []);
  assert.deepEqual(resolveOptionalModules({ bundles: [] }), []);
  assert.deepEqual(resolveOptionalModules({ bundles: ['unknown-feature'], modules: { explainer: false } }), []);

  const enabled = resolveOptionalModules({
    bundles: ['translation', 'explainer', 'admin', 'voice', 'documents'],
  });
  assert.deepEqual(enabled, [
    { name: 'translate', specifier: '../translate/pipeline.js' },
    { name: 'explainer', specifier: '../explainer/panel.js' },
    { name: 'control-panel', specifier: '../control-panel/panel.js' },
    { name: 'voice', specifier: '../voice/session.js' },
  ]);
});

test('createWorkspaceShell loads ZERO optional modules and opens ZERO optional sockets when disabled', async () => {
  const { doc, win, elements } = createFakeDom();
  const sockets = [];
  const watches = [];
  const loadedNames = [];

  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/capabilities') return jsonResponse({ bundles: [] });
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path === '/api/version') return jsonResponse({ version: '0.1.0' });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    moduleLoader: async (name) => {
      loadedNames.push(name);
      return {};
    },
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });

  assert.deepEqual(loadedNames, []);
  assert.deepEqual(shell.enabledModules, []);
  assert.equal(shell.loadedModules.size, 0);
  // Only core main terminal (/ws) and core reading watch (/api/read/watch) are opened; zero optional sockets/watches!
  assert.deepEqual(sockets.map((s) => s.url), ['ws://127.0.0.1:8855/ws']);
  assert.deepEqual(watches.map((w) => w.url), ['/api/read/watch']);
  // Optional feature buttons remain hidden and cannot be mounted when disabled.
  for (const id of ['toggle-translate', 'toggle-explainer', 'toggle-control-panel', 'toggle-voice']) {
    assert.equal(elements.get(id).hidden, true);
  }
  assert.equal(shell.setActiveOptionalPanel('explainer'), false);
  assert.equal(elements.get('optional-panels').hidden, true);

  shell.dispose();
  assert.equal(shell.disposed, true);
  assert.equal(sockets[0].closed, true);
  assert.equal(watches[0].closed, true);
  assert.equal(win.listenerCount('message'), 0);
  assert.equal(win.listenerCount('pagehide'), 0);
});

test('createWorkspaceShell dynamically loads only declared optional modules and dispose cleans up everything', async () => {
  const { doc, win, elements } = createFakeDom();
  const sockets = [];
  const watches = [];
  const loaded = [];
  let disposedModuleCount = 0;
  let timerFired = false;

  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['explainer', 'voice'] },
    moduleLoader: async (name, specifier) => {
      loaded.push({ name, specifier });
      return {
        name,
        dispose() { disposedModuleCount++; },
      };
    },
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });

  assert.deepEqual(loaded, [
    { name: 'explainer', specifier: '../explainer/panel.js' },
    { name: 'voice', specifier: '../voice/session.js' },
  ]);
  assert.equal(elements.get('toggle-explainer').hidden, false);
  assert.equal(elements.get('toggle-voice').hidden, false);
  assert.equal(elements.get('toggle-translate').hidden, true);
  assert.equal(elements.get('toggle-control-panel').hidden, true);

  // Clicking explainer button opens its panel; clicking disabled control-panel is refused.
  elements.get('toggle-explainer').dispatch('click');
  assert.equal(elements.get('optional-panels').hidden, true);
  assert.equal(elements.get('explainer-panel').hidden, false);
  assert.equal(elements.get('voice-panel').hidden, true);
  assert.equal(shell.setActiveOptionalPanel('control-panel'), false);

  // Toggling system shell opens /ws/sys; collapsing closes it cleanly.
  elements.get('sys-shell-toggle').dispatch('click');
  assert.equal(elements.get('sys-shell-drawer').hidden, false);
  assert.equal(sockets.length, 2);
  assert.equal(sockets[1].url, 'ws://127.0.0.1:8855/ws/sys');

  // Read mode locks textareas readOnly before blurring.
  elements.get('term-read-mode').dispatch('click');
  assert.equal(elements.get('terminal-main-input').readOnly, true);
  assert.equal(elements.get('terminal-main-input').blurred, 1);

  // Tracked timer is canceled on dispose.
  shell.scheduleTimer(() => { timerFired = true; }, 50);

  shell.dispose();
  assert.equal(disposedModuleCount, 2);
  assert.equal(sockets.every((s) => s.closed), true);
  assert.equal(watches.every((w) => w.closed), true);
  assert.equal(win.listenerCount('message'), 0);
  assert.equal(elements.get('toggle-explainer').listenerCount('click'), 0);
  assert.equal(elements.get('sys-shell-toggle').listenerCount('click'), 0);

  await new Promise((resolve) => setTimeout(resolve, 75));
  assert.equal(timerFired, false);
});

test('index.html loads /static assets, sandbox iframe NEVER includes allow-same-origin, and app.css uses shared tokens cleanly', async () => {
  const html = await readFile(new URL('../index.html', import.meta.url), 'utf8');
  const css = await readFile(new URL('../app.css', import.meta.url), 'utf8');

  // Verify /static asset URLs for mpworkspace serving index.html at / and assets at /static/(.+).
  assert.match(html, /<link\s+rel="stylesheet"\s+href="\/static\/shared\/tokens\.css">/);
  assert.match(html, /<link\s+rel="stylesheet"\s+href="\/static\/app\.css">/);
  assert.match(html, /<script\s+type="module"\s+src="\/static\/entries\/main-entry\.js"><\/script>/);

  const iframeTags = html.match(/<iframe\b[^>]*>/gi) ?? [];
  assert.equal(iframeTags.length, 1);
  assert.match(iframeTags[0], /\bsandbox="allow-scripts"/);
  assert.doesNotMatch(html, /allow-same-origin/i);
  assert.match(html, /id="winstrip"/);
  assert.match(html, /id="pvstrip"/);
  assert.match(html, /id="workspace-root"/);

  // Verify app.css has no redundant @import, uses shared tokens, no hardcoded colors, and single focus-ring rule.
  assert.doesNotMatch(css, /@import/i);
  assert.doesNotMatch(css, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(css, /rgb\(|rgba\(|hsl\(|hsla\(/i);
  assert.doesNotMatch(css, /amber|yellow|neon|badge-dot|status-dot/i);
  assert.match(css, /var\(--surface\)/);
  assert.match(css, /var\(--ctl-md-r\)/);
  assert.equal((css.match(/var\(--focus-ring\)/g) ?? []).length, 1);
});

test('ExplainerController failure path, resync event, and close fence late events', async () => {
  const sources = [];
  let jobCalls = 0;
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/explain/ask') return jsonResponse({ error: 'unavailable', detail: 'Upstream unavailable' }, 503);
      if (path.startsWith('/api/explain/job')) {
        jobCalls++;
        return jsonResponse({ jobs: [] });
      }
      return jsonResponse({ events: [], total: 0, offset: 0 });
    },
  });

  const controller = createExplainerController({
    api,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
  });
  await controller.refresh();
  assert.equal(jobCalls, 1);

  // A rejected ask surfaces the server detail and returns the question to the composer.
  const failed = await controller.submitAsk('Keep this draft');
  assert.equal(failed.ok, false);
  assert.equal(controller.state.notice.text, 'Upstream unavailable');
  assert.equal(controller.state.draft, 'Keep this draft');

  // A named resync frame reloads the stream silently (job snapshots follow as frames); the draft is untouched.
  sources[0].emit('resync', { lastEventId: '3', data: JSON.stringify({ seq: 3 }) });
  await tick();
  await tick();
  assert.equal(jobCalls, 1);
  sources[0].emit('message', { data: JSON.stringify({ type: 'explain_job', job_id: 'job-resync', eid: 'main', kind: 'ask', status: 'running', stage: 'generate', updated_at: 5, cancellable: true }) });
  assert.equal(controller.state.draft, 'Keep this draft');
  assert.equal(controller.state.activeJob?.job_id, 'job-resync');

  controller.close();
  // Late watch events and post-close operations are fenced.
  sources[0].emit('message', { data: JSON.stringify({ type: 'explain_job', job_id: 'job-resync', eid: 'main', status: 'completed', updated_at: 9 }) });
  assert.equal(controller.state.jobs.find((j) => j.job_id === 'job-resync').status, 'running');
  assert.equal((await controller.submitAsk('after')).reason, 'closed');
  assert.equal((await controller.cancelActiveJob('job-resync')).reason, 'closed');
});

test('createWorkspaceShell respects detached surface, eviction badge, and real dynamic import loader', async () => {
  const { doc, win, elements } = createFakeDom();
  const sockets = [];
  const watches = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path === '/api/version') return jsonResponse({ version: '0.1.0' });
      return jsonResponse({});
    },
  });

  // Detached surface never opens terminal sockets.
  win.location.search = '?pop=1';
  const detached = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });
  assert.equal(sockets.length, 0);
  detached.dispose();

  // Default moduleLoader dynamically imports real ES modules only for enabled capabilities.
  win.location.search = '';
  const live = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['explainer', 'translate'] },
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });

  assert.equal(typeof live.loadedModules.get('explainer')?.createExplainerController, 'function');
  assert.equal(typeof live.loadedModules.get('translate')?.checkableProse, 'function');
  assert.equal(live.loadedModules.has('voice'), false);
  assert.equal(live.loadedModules.has('control-panel'), false);

  // Eviction close (4409) updates status badge to alert and exposes explicit reclaim button.
  sockets[0].onopen();
  assert.equal(elements.get('ws-status').textContent, 'Connected');
  assert.equal(elements.get('ws-status').classList.contains('is-active'), true);
  sockets[0].onclose({ code: 4409 });
  assert.equal(elements.get('ws-status').textContent, 'Evicted');
  assert.equal(elements.get('ws-status').classList.contains('is-alert'), true);
  assert.equal(elements.get('term-reclaim').hidden, false);

  // Explicit click on Reclaim opens a new active /ws socket.
  elements.get('term-reclaim').dispatch('click');
  assert.equal(sockets.length, 2);
  assert.equal(sockets[1].url, 'ws://127.0.0.1:8855/ws');
  live.dispose();
});

test('ExplainerController normalizes named SSE frames that omit the legacy type field', async () => {
  const sources = [];
  const api = createApiClient({
    fetchImpl: async () => jsonResponse({ jobs: [] }),
  });

  const controller = createExplainerController({
    api,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
  });

  // Servers may frame legacy payloads as named events (event: explain_job) without a `type` field.
  sources[0].emit('explain_job', {
    lastEventId: '1',
    data: JSON.stringify({ job_id: 'job-sse', eid: 'main', kind: 'ask', status: 'running', stage: 'generate', updated_at: 1 }),
  });
  assert.equal(controller.state.activeJob.job_id, 'job-sse');
  sources[0].emit('explain_update', {
    lastEventId: '2',
    data: JSON.stringify({ eid: 'main', new_event: { id: 'a1', role: 'assistant', text: 'named frame' } }),
  });
  assert.equal(controller.state.events[0].text, 'named frame');
  // Legacy unnamed frames carry `type` themselves.
  sources[0].emit('message', {
    data: JSON.stringify({ type: 'explain_job', job_id: 'job-sse', eid: 'main', kind: 'ask', status: 'completed', stage: 'completed', updated_at: 2 }),
  });
  assert.equal(controller.state.activeJob, null);
  // Malformed frames are dropped without touching state.
  sources[0].emit('message', { data: '{not json' });
  assert.equal(controller.state.events.length, 1);
  controller.close();
});

test('ExplainerController connectWatch recovers cleanly after fatal EventSource close (readyState === 2)', async () => {
  const sources = [];
  const api = createApiClient({
    fetchImpl: async () => jsonResponse({ jobs: [] }),
  });

  const controller = createExplainerController({
    api,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
  });

  sources[0].emit('open');
  sources[0].emit('explain_job', {
    lastEventId: '7',
    data: JSON.stringify({ job_id: 'job-rec', eid: 'main', status: 'running', updated_at: 1, bus_epoch: 'ep-rec' }),
  });
  assert.equal(controller.state.watchStatus, 'open');

  // Fatal close: EventSource transitions to readyState=2 and fires error.
  sources[0].readyState = 2;
  sources[0].emit('error');
  assert.equal(controller.state.watchStatus, 'closed');
  assert.equal(sources[0].closed, true);

  // Calling connectWatch() recovers immediately via reconnectWithCursor instead of returning false forever.
  assert.equal(controller.connectWatch(), true);
  assert.equal(sources.length, 2);
  const params = new URLSearchParams(sources[1].url.split('?')[1] ?? '');
  assert.equal(params.get('after'), '7');
  assert.equal(params.get('epoch'), 'ep-rec');
  assert.equal(controller.state.watchStatus, 'connecting');

  // While open/connecting, connectWatch() remains idempotent and returns false.
  assert.equal(controller.connectWatch(), false);
  controller.close();
});

test('ExplainerController fences submit races: watch completion before the ask reply, and close during the POST', async () => {
  // Case A: the watch completes the job before the (older) ask reply arrives; the reply must not revert it.
  const askGate = Promise.withResolvers();
  const requestsA = [];
  const sourcesA = [];
  const apiA = createApiClient({
    fetchImpl: async (path, init) => {
      requestsA.push({ path, method: init?.method ?? 'GET' });
      if (path === '/api/explain/ask') {
        await askGate.promise;
        return jsonResponse({ ok: true, job: { job_id: 'job-race', eid: 'main', kind: 'ask', status: 'queued', stage: 'queued', updated_at: 1 } });
      }
      return jsonResponse({ jobs: [{ job_id: 'job-race', eid: 'main', kind: 'ask', status: 'completed', stage: 'completed', updated_at: 3 }] });
    },
  });

  const ctrlA = createExplainerController({
    api: apiA,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sourcesA.push(src);
      return src;
    },
  });
  sourcesA[0].emit('open');
  const pendingAsk = ctrlA.submitAsk('race question');
  assert.equal(ctrlA.state.submitting, true);
  // A second submit while the first is in flight is refused client-side without a POST.
  assert.equal((await ctrlA.submitAsk('again')).reason, 'busy');
  sourcesA[0].emit('message', { data: JSON.stringify({ type: 'explain_job', job_id: 'job-race', eid: 'main', status: 'completed', stage: 'completed', updated_at: 3 }) });
  askGate.resolve();
  const okRes = await pendingAsk;
  assert.equal(okRes.ok, true);
  assert.deepEqual(ctrlA.state.jobs.map((j) => [j.job_id, j.status]), [['job-race', 'completed']]);
  assert.equal(ctrlA.state.draft, '', 'a completed job never resurrects its draft');
  assert.equal(requestsA.filter((r) => r.path === '/api/explain/ask').length, 1);
  ctrlA.close();

  // Case B: close() while the ask POST is in flight leaves state untouched after the reply.
  const closeGate = Promise.withResolvers();
  const apiB = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/explain/ask') {
        await closeGate.promise;
        return jsonResponse({ error: 'bad', detail: 'rejected' }, 400);
      }
      return jsonResponse({ jobs: [] });
    },
  });
  const ctrlB = createExplainerController({ api: apiB, connectOnInit: false });
  const inFlight = ctrlB.submitAsk('closing question');
  ctrlB.close();
  closeGate.resolve();
  await inFlight;
  assert.equal(ctrlB.state.draft, '');
  assert.equal(ctrlB.state.notice, null);
  assert.deepEqual(ctrlB.state.jobs, []);
});

test('ExplainerController keys inline note proposals on a null prototype immune to __proto__ and inherited keys', async () => {
  const api = createApiClient({ fetchImpl: async () => jsonResponse({ jobs: [] }) });
  const controller = createExplainerController({ api, connectOnInit: false });
  assert.equal(controller.state.inlineProposals.toString, undefined);
  controller.setInlineProposal('__proto__', { title: 'proto draft' });
  controller.setInlineProposal('toString', { title: 'string draft' });
  controller.foldInlineProposal('constructor');

  const proposals = controller.state.inlineProposals;
  assert.equal(Object.getPrototypeOf(proposals), null);
  assert.equal(proposals.constructor, undefined);
  assert.deepEqual(proposals['__proto__'], { title: 'proto draft' });
  assert.deepEqual(proposals.toString, { title: 'string draft' });
  assert.equal(Object.getPrototypeOf(controller.state.inlineFolded), null);
  assert.equal(controller.state.inlineFolded.constructor, true);
  controller.clearInlineProposal('__proto__');
  assert.equal(Object.hasOwn(controller.state.inlineProposals, '__proto__'), false);
  assert.equal(({}).title, undefined);
  controller.close();
});

test('resolveOptionalModules and createWorkspaceShell reject prototype property names cleanly', async () => {
  assert.deepEqual(
    resolveOptionalModules({ bundles: ['constructor', '__proto__', 'toString', 'valueOf', 'hasOwnProperty'] }),
    [],
  );
  assert.deepEqual(
    resolveOptionalModules({ modules: { constructor: true, toString: true, __proto__: true } }),
    [],
  );

  const { doc, win } = createFakeDom();
  const sockets = [];
  const watches = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/capabilities') {
        return jsonResponse({ bundles: ['constructor', '__proto__', 'toString'] });
      }
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });
  assert.deepEqual(shell.enabledModules, []);
  assert.equal(shell.loadedModules.size, 0);
  shell.dispose();
});

test('createWorkspaceShell disposes listeners, watch, and partial modules when async boot fails', async () => {
  const { doc, win, elements } = createFakeDom();
  const watches = [];
  const sockets = [];
  let firstModuleDisposed = 0;

  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  await assert.rejects(
    createWorkspaceShell({
      document: doc,
      window: win,
      api,
      capabilities: { bundles: ['explainer', 'voice'] },
      moduleLoader: async (name) => {
        if (name === 'explainer') {
          return { dispose() { firstModuleDisposed++; } };
        }
        throw new Error('module load failed');
      },
      socketFactory(url) {
        const sock = { url, closed: false, close() { this.closed = true; } };
        sockets.push(sock);
        return sock;
      },
      watchFactory(url) {
        const src = createFakeEventSource(url);
        watches.push(src);
        return src;
      },
    }),
    /module load failed/,
  );

  // Zero leaked listeners, open watch EventSources, or partially loaded modules.
  assert.equal(firstModuleDisposed, 1);
  assert.equal(watches.length, 1);
  assert.equal(watches[0].closed, true);
  assert.equal(sockets.length, 0);
  assert.equal(win.listenerCount('message'), 0);
  assert.equal(win.listenerCount('pagehide'), 0);
  assert.equal(elements.get('sys-shell-toggle').listenerCount('click'), 0);
  assert.equal(elements.get('toggle-explainer').listenerCount('click'), 0);
});

test('system shell opens passively when hidden, keeps its connection on collapse, and can explicitly reclaim', async () => {
  const { doc, win, elements } = createFakeDom({ visibilityState: 'hidden' });
  const sockets = [];
  const watches = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });

  // A page loaded while hidden (e.g. woken by a push) never claims the main terminal lease.
  assert.equal(sockets.length, 0);

  // Programmatic setSysShellOpen(true) while hidden MUST connect passively (no active takeover).
  shell.setSysShellOpen(true);
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].url, 'ws://127.0.0.1:8855/ws/sys?passive=1');

  const sys = sockets[0];
  const frames = [];
  sys.send = (data) => frames.push(JSON.parse(data));
  sys.onopen();

  // Collapsing releases the selection but reopening reuses the live socket.
  elements.get('sys-shell-close').dispatch('click');
  assert.equal(elements.get('sys-shell-drawer').hidden, true);
  assert.deepEqual(frames, [['selection_release']]);
  assert.equal(sys.closed, false);
  sys.onmessage({ data: '["stdout","hidden output"]' });
  assert.equal(elements.get('terminal-sys-output').textContent, '');
  elements.get('sys-shell-toggle').dispatch('click');
  assert.equal(elements.get('sys-shell-drawer').hidden, false);
  assert.equal(elements.get('terminal-sys-output').textContent, 'hidden output');
  assert.equal(sockets.length, 1);

  // A sys-originated collapse uses the same path. An actual eviction still needs an active reclaim.
  sys.onmessage({ data: '["panel","close"]' });
  assert.equal(elements.get('sys-shell-drawer').hidden, true);
  await sys.onclose({ code: 4409 });
  elements.get('sys-shell-toggle').dispatch('click');
  assert.equal(sockets.length, 2);
  assert.equal(sockets[1].url, 'ws://127.0.0.1:8855/ws/sys');

  // Becoming visible resumes the main terminal immediately.
  doc.visibilityState = 'visible';
  doc.dispatch?.('visibilitychange');
  if (doc.dispatch) assert.equal(sockets.some((s) => s.url === 'ws://127.0.0.1:8855/ws'), true);

  shell.dispose();
});

test('createWorkspaceShell never queries optional Wave 7 endpoints when disabled and never queries tmux when detached', async () => {
  const { doc, win } = createFakeDom();
  win.location.search = '?pop=1';
  const seenPaths = [];
  const sockets = [];
  const watches = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      seenPaths.push(path);
      if (path === '/api/capabilities') return jsonResponse({ bundles: [] });
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory(url) {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });

  assert.equal(await shell.refreshTmuxWindows(), null);
  assert.equal(seenPaths.some((p) => p.startsWith('/api/tmux/')), false);
  assert.equal(seenPaths.some((p) => p.startsWith('/api/admin/policy/')), false);
  assert.equal(seenPaths.some((p) => p === '/api/hosts/stats' || p === '/api/vpnbox/status' || p === '/api/colab/status'), false);
  assert.equal(seenPaths.some((p) => p === '/api/translate'), false);
  assert.equal(seenPaths.some((p) => p.startsWith('/api/voice/')), false);
  assert.equal(sockets.length, 0);
  shell.dispose();
});

test('createWorkspaceShell skips boot /api/tmux/windows when capabilities disable tmux and sends { i: idx } on windowStrip select', async () => {
  const { doc, win } = createFakeDom();
  const { createFakeDocument } = await import('./helpers/fake-dom.mjs');
  const tree = createFakeDocument();
  tree.register('winstrip', 'nav');
  tree.register('winstrip-trigger', 'button');
  tree.register('winstrip-menu', 'div', { hidden: true });
  const origGet = doc.getElementById;
  doc.getElementById = (id) => tree.getElementById(id) ?? origGet(id);
  doc.createElement = tree.createElement;

  const calls = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      calls.push({ path, method: init?.method ?? 'GET', body });
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });

  // Case 1: capabilities.tmux === false skips boot /api/tmux/windows
  const shellA = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [], tmux: false },
    renderers: {},
    socketFactory: (url) => ({ url, closed: false, close() { this.closed = true; } }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  await tick();
  assert.equal(calls.some((c) => c.path === '/api/tmux/windows'), false);

  // Clicking a rendered window button sends the canonical { i: idx } wire contract.
  shellA.windowStrip.setItems([{ id: 3, index: 3, name: 'dev', label: '3: dev', active: false }]);
  tree.getElementById('winstrip').querySelector('button[data-win-index="3"]').click();
  await tick();
  assert.deepEqual(
    calls.filter((c) => c.path === '/api/tmux/select').map((c) => c.body),
    [{ i: 3 }],
  );
  shellA.dispose();

  // Case 2: capabilities.modules.tmux === false also skips boot /api/tmux/windows
  calls.length = 0;
  const shellB = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [], modules: { tmux: false } },
    renderers: {},
    socketFactory: (url) => ({ url, closed: false, close() { this.closed = true; } }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  await tick();
  assert.equal(calls.some((c) => c.path === '/api/tmux/windows'), false);
  shellB.dispose();
});

test('S-22: SysTerm handles selection_error in status bar, resets via POST /api/systerm/reset, and auto-collapses on rc=0', async () => {
  const { doc, win, elements } = createFakeDom();
  for (const [id, extra] of [
    ['systermstat', {}],
    ['systermreconn', { hidden: true }],
    ['systermreset', {}],
  ]) elements.set(id, createFakeElement(id, extra));
  const sockets = [];
  const posts = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      if (init?.method === 'POST') posts.push(path);
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });
  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory: (url) => createFakeEventSource(url),
  });

  elements.get('sys-shell-toggle').dispatch('click');
  const sysSock = sockets.find((s) => s.url.includes('/ws/sys'));
  assert.ok(sysSock);
  sysSock.onopen();
  sysSock.onmessage({ data: '["selection_error","copy mode blocked"]' });
  assert.equal(elements.get('systermstat').textContent, 'copy mode blocked');
  assert.equal(elements.get('terminal-sys-output').textContent, '');

  // Reset posts /api/systerm/reset and reconnects without collapsing drawer.
  elements.get('systermreset').dispatch('click');
  await tick();
  await tick();
  assert.equal(posts.includes('/api/systerm/reset'), true);
  assert.equal(elements.get('sys-shell-drawer').hidden, false);
  const sysSock2 = sockets.filter((s) => s.url.includes('/ws/sys')).at(-1);
  assert.notEqual(sysSock2, sysSock);
  sysSock2.onopen();

  // Normal PTY exit rc=0 clears output and auto-collapses drawer.
  sysSock2.onmessage({ data: '["stdout","bye"]' });
  sysSock2.onmessage({ data: '["disconnect",1,0]' });
  await sysSock2.onclose({ code: 1000 });
  assert.equal(elements.get('sys-shell-drawer').hidden, true);
  assert.equal(elements.get('terminal-sys-output').textContent, '');
  assert.equal(elements.get('systermreconn').hidden, true);
  shell.dispose();
});

test('S-23 & S-28: ?passive=1 and SW notification_click stay passive; #logout hides on loopback and confirms on remote; #codebtn opens code in 1 click', async () => {
  // Case A: ?passive=1 on loopback
  const swListeners = new Map();
  const { doc, win, elements } = createFakeDom();
  doc.createElement = (tag) => ({ ...createFakeElement(tag), tagName: tag.toUpperCase() });
  elements.get('control-panel-pane').appendChild = () => {};
  elements.set('logout', createFakeElement('logout', { attributes: { href: '/logout' } }));
  elements.set('codebtn', createFakeElement('codebtn', { hidden: true }));
  win.location.search = '?passive=1';
  win.navigator = {
    serviceWorker: {
      addEventListener(type, fn) {
        if (!swListeners.has(type)) swListeners.set(type, new Set());
        swListeners.get(type).add(fn);
      },
      removeEventListener(type, fn) { swListeners.get(type)?.delete(fn); },
    },
  };
  const sockets = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });
  let codeOpened = 0;
  const shellA = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['control-panel'] },
    moduleLoader: async () => ({}),
    viewLoader: async () => ({
      mountControlPanel: () => ({
        root: createFakeElement('cp'),
        activate() {},
        deactivate() {},
        dispose() {},
        code: { open() { codeOpened += 1; }, close() {} },
      }),
    }),
    socketFactory: (url) => {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory: (url) => createFakeEventSource(url),
  });
  assert.equal(sockets[0].url, 'ws://127.0.0.1:8855/ws?passive=1', '?passive=1 dials passive /ws');
  assert.equal(elements.get('logout').hidden, true, '#logout hidden on 127.0.0.1');
  assert.equal(elements.get('logout').getAttribute('href'), null);
  assert.equal(elements.get('codebtn').hidden, false, '#codebtn shown when control-panel enabled');
  // 1-click #codebtn opens code layer directly.
  elements.get('codebtn').dispatch('click');
  assert.equal(codeOpened, 1);
  // SW notification_click keeps passive mode latched until explicit reclaim.
  for (const fn of swListeners.get('message') ?? []) fn({ data: { type: 'notification_click', passive: true } });
  elements.get('term-reclaim').dispatch('click');
  await sockets[0].onclose({ code: 4409 });
  elements.get('term-reclaim').dispatch('click');
  assert.equal(sockets.at(-1).url, 'ws://127.0.0.1:8855/ws');
  shellA.dispose();

  // Case B: remote host confirms before navigating to /logout
  const remote = createFakeDom();
  const logoutEl = createFakeElement('logout', { attributes: { href: '/logout' } });
  remote.elements.set('logout', logoutEl);
  remote.win.location = { protocol: 'https:', host: 'remote.example.test', hostname: 'remote.example.test', search: '', href: 'https://remote.example.test/' };
  let confirmResult = false;
  let confirmCalls = 0;
  remote.win.confirm = () => { confirmCalls += 1; return confirmResult; };
  const shellB = await createWorkspaceShell({
    document: remote.doc,
    window: remote.win,
    api,
    capabilities: { bundles: [] },
    socketFactory: (url) => ({ url, closed: false, close() { this.closed = true; } }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  assert.equal(logoutEl.hidden, false);
  let prevented = false;
  logoutEl.dispatch('click', { preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(confirmCalls, 1);
  assert.equal(remote.win.location.href, 'https://remote.example.test/');
  confirmResult = true;
  logoutEl.dispatch('click', { preventDefault() {} });
  assert.equal(remote.win.location.href, '/logout');
  shellB.dispose();
});

test('P1-11 (S-23): ?pane=files lands on files pane on narrow viewport and reconnect re-evaluates passivity', async () => {
  const { doc, win, elements } = createFakeDom();
  const mainEl = createFakeElement('ws-main');
  elements.set('ws-main', mainEl);
  const bodyEl = createFakeElement('body');
  doc.body = bodyEl;
  win.location.search = '?pane=files';
  win.matchMedia = (q) => ({
    matches: q.includes('(max-width: 820px)'),
    addEventListener() {},
    removeEventListener() {},
  });

  const sockets = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory: (url) => createFakeEventSource(url),
  });

  assert.equal(mainEl.getAttribute('data-pane'), 'files', '?pane=files initializes mobilePane to files');
  assert.equal(sockets[0].url, 'ws://127.0.0.1:8855/ws?passive=1', 'narrow ?pane=files connects passively');
  assert.equal(bodyEl.classList.contains('ws-narrow'), true, 'narrow viewport marks body.ws-narrow');
  assert.equal(bodyEl.classList.contains('ws-touch-ui'), true, 'narrow viewport marks body.ws-touch-ui');
  shell.dispose();
});

test('per-device layoutMode & keybarMode overrides sync root classes, persist to localStorage, and reclaim passive terminal on deliberate single->multi', async () => {
  const { createFakeDocument, createFakeWindow } = await import('./helpers/fake-dom.mjs');
  const { NARROW_MEDIA_QUERY } = await import('../shared/layout-prefs.js');
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'http://127.0.0.1:8855' });
  win.location.search = '?pane=files';
  let narrowMatches = true;
  const listeners = new Map();
  win.matchMedia = (q) => ({
    media: q,
    get matches() { return q === NARROW_MEDIA_QUERY ? narrowMatches : false; },
    addEventListener(type, fn) {
      const list = listeners.get(q) ?? [];
      list.push(fn);
      listeners.set(q, list);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(q) ?? [];
      listeners.set(q, list.filter((f) => f !== fn));
    },
  });
  for (const id of ['ws-main', 'terminal-pane', 'files-pane', 'preview-pane', 'layout-studio-btn', 'tabs']) {
    const el = doc.createElement('div');
    el.id = id;
    doc.body.appendChild(el);
  }
  const sockets = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });
  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    watchFactory: (url) => createFakeEventSource(url),
  });

  // Portrait tablet (narrowMatches=true, pointer:fine) starts in narrow + touch-ui mode and connects passively on ?pane=files.
  assert.equal(doc.documentElement.classList.contains('ws-narrow'), true);
  assert.equal(doc.documentElement.classList.contains('ws-wide'), false);
  assert.equal(doc.documentElement.classList.contains('ws-touch-ui'), true);
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].url, 'ws://127.0.0.1:8855/ws?passive=1');

  // Simulate passive socket eviction (4409) before deliberate single -> multi switch.
  sockets[0].onclose?.({ code: 4409 });

  // Open Layout Studio (accessible in narrow mode because #layout-studio-btn dropped ws-desktop-only).
  doc.getElementById('layout-studio-btn').click();
  const modal = doc.getElementById('layout-studio');
  assert.ok(modal && !modal.hidden);

  // Switch to 'multi' -> immediately flips to ws-wide, saves to localStorage, and reclaims passive terminal lease!
  modal.querySelector('[data-device-layout="multi"]').click();
  assert.equal(win.localStorage.getItem('ws:layout-mode'), 'multi');
  assert.equal(doc.documentElement.classList.contains('ws-wide'), true);
  assert.equal(doc.documentElement.classList.contains('ws-narrow'), false);
  assert.equal(doc.documentElement.classList.contains('ws-touch-ui'), false);
  assert.equal(sockets.length, 2, 'deliberate single -> multi reclaims evicted passive terminal');
  assert.equal(sockets[1].url, 'ws://127.0.0.1:8855/ws', 'reclaimed terminal connects non-passively');

  // Toggle keybar override to 'show', then 'hide', then 'auto'.
  modal.querySelector('[data-device-keybar="show"]').click();
  assert.equal(win.localStorage.getItem('ws:keybar-mode'), 'show');
  assert.equal(doc.documentElement.classList.contains('ws-keybar-on'), true);
  assert.equal(doc.documentElement.classList.contains('ws-keybar-off'), false);

  modal.querySelector('[data-device-keybar="hide"]').click();
  assert.equal(win.localStorage.getItem('ws:keybar-mode'), 'hide');
  assert.equal(doc.documentElement.classList.contains('ws-keybar-on'), false);
  assert.equal(doc.documentElement.classList.contains('ws-keybar-off'), true);

  // Switch back to 'single' even on a wide viewport (narrowMatches=false).
  narrowMatches = false;
  modal.querySelector('[data-device-layout="single"]').click();
  assert.equal(doc.documentElement.classList.contains('ws-narrow'), true);
  assert.equal(doc.documentElement.classList.contains('ws-wide'), false);
  assert.equal(doc.documentElement.classList.contains('ws-touch-ui'), true);

  shell.dispose();
});

test('per-device popoutMode follows PWA and phone media, with local overrides independent of layout and pointer', async (t) => {
  const { createFakeDocument, createFakeWindow, tick } = await import('./helpers/fake-dom.mjs');
  const { NARROW_MEDIA_QUERY } = await import('../shared/layout-prefs.js');
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'http://127.0.0.1:8855' });
  const studioBtn = doc.register('layout-studio-btn', 'button');
  doc.register('control-panel-pane');
  const queries = new Map();
  const events = [];
  win.matchMedia = (query) => {
    if (!queries.has(query)) {
      const listeners = new Set();
      queries.set(query, {
        matches: false,
        addEventListener(type, fn) { if (type === 'change') listeners.add(fn); },
        removeEventListener(type, fn) { if (type === 'change') listeners.delete(fn); },
        dispatch() {
          events.push(query);
          for (const fn of listeners) fn({ matches: this.matches });
        },
      });
    }
    return queries.get(query);
  };
  function changeMedia(width, height, { coarse = true, standalone = false } = {}) {
    win.innerWidth = width;
    win.innerHeight = height;
    const changes = [];
    for (const [query, matches] of [
      [NARROW_MEDIA_QUERY, width <= 820 || (height > width && width <= 1180)],
      ['(pointer: coarse)', coarse],
      ['(display-mode: standalone)', standalone],
      ['(max-width: 600px)', width <= 600],
    ]) {
      const media = win.matchMedia(query);
      if (media.matches !== matches) {
        media.matches = matches;
        changes.push(media);
      }
    }
    for (const media of changes) media.dispatch();
  }
  const popupUrls = [];
  win.open = () => ({ location: { replace: (url) => popupUrls.push(url) } });
  let onCodePop;
  const api = createApiClient({ fetchImpl: async () => jsonResponse({ ok: true }) });
  const boot = () => createWorkspaceShell({
    document: doc, window: win, api,
    capabilities: { bundles: ['control-panel'] },
    renderers: {},
    moduleLoader: async () => ({}),
    viewLoader: async () => ({ mountControlPanel(options) {
      onCodePop = options.onCodePop;
      return { code: {} };
    } }),
    socketFactory: (url) => ({ url, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  function assertPopoutOff(off, label) {
    for (const el of [doc.documentElement, doc.body]) {
      assert.equal(el.classList.contains('ws-popout-off'), off, label);
    }
  }

  // iOS standalone is detected even when the display-mode media query is false.
  changeMedia(1280, 800);
  win.navigator.standalone = true;
  let shell = await boot();
  t.after(() => shell.dispose());
  assertPopoutOff(true, 'iOS home-screen app');
  studioBtn.click();
  const modal = doc.getElementById('layout-studio');
  assert.ok(modal && !modal.hidden);
  const note = modal.querySelector('#ls-popout-auto-note');
  assert.match(note.textContent, /当前隐藏/);

  win.navigator.standalone = false;
  changeMedia(960, 1440);
  assert.equal(doc.documentElement.classList.contains('ws-narrow'), true);
  assertPopoutOff(false, 'Linux tablet in portrait, despite single-pane layout');
  changeMedia(1280, 800);
  assertPopoutOff(false, 'Linux tablet in landscape, despite coarse pointer');
  assert.match(note.textContent, /当前显示/);
  changeMedia(1440, 900, { coarse: false });
  assertPopoutOff(false, 'desktop browser');
  events.length = 0;
  changeMedia(1440, 900, { coarse: false, standalone: true });
  assert.deepEqual(events, ['(display-mode: standalone)']);
  assertPopoutOff(true, 'installed PWA on desktop');
  assert.match(note.textContent, /当前隐藏/);
  changeMedia(1440, 900, { coarse: false });
  assertPopoutOff(false, 'return to browser mode');
  changeMedia(601, 852);
  assertPopoutOff(false, 'just above the phone breakpoint');
  events.length = 0;
  changeMedia(600, 852);
  assert.deepEqual(events, ['(max-width: 600px)']);
  assertPopoutOff(true, 'phone cutoff, without a layout or pointer change');
  changeMedia(393, 852);
  assertPopoutOff(true, 'phone');
  assert.equal(onCodePop(), false);

  function selectMode(mode, off) {
    const btn = modal.querySelector(`[data-device-popout="${mode}"]`);
    btn.click();
    assert.equal(btn.getAttribute('aria-pressed'), 'true');
    assert.equal(win.localStorage.getItem('ws:popout-mode'), mode);
    assertPopoutOff(off, mode);
  }
  selectMode('show', false);
  assert.match(note.textContent, /当前隐藏/, 'the note describes auto even when show overrides it');
  assert.equal(onCodePop(), true, 'show allows code detachment even on a coarse phone');
  await tick();
  assert.equal(new URL(popupUrls[0]).searchParams.get('win'), 'code');
  changeMedia(1280, 800, { coarse: false });
  selectMode('hide', true);
  assert.equal(onCodePop(), false, 'hide blocks code detachment on desktop');
  assert.equal(popupUrls.length, 1);
  selectMode('auto', false);
  selectMode('hide', true);
  // Per-device previewMode persists in ws:preview-mode and reacts to cross-window storage events.
  const zhPreviewBtn = modal.querySelector('[data-device-preview="zh"]');
  const bothPreviewBtn = modal.querySelector('[data-device-preview="both"]');
  zhPreviewBtn.click();
  assert.equal(win.localStorage.getItem('ws:preview-mode'), 'zh');
  assert.equal(zhPreviewBtn.getAttribute('aria-pressed'), 'true');
  win.dispatch('storage', { key: 'ws:preview-mode', newValue: 'both' });
  assert.equal(bothPreviewBtn.getAttribute('aria-pressed'), 'true');
  shell.dispose();
  shell = await boot();
  assertPopoutOff(true, 'persisted hide is read on the next boot');
  studioBtn.click();
  assert.equal(doc.getElementById('layout-studio').querySelector('[data-device-preview="zh"]').getAttribute('aria-pressed'), 'true');
});

test('P1-12 (S-28): #codebtn opens code layer independently without loading Bifrost, and closing code does not trap user in Bifrost', async () => {
  const { createFakeDocument, createFakeWindow } = await import('./helpers/fake-dom.mjs');
  const { mountControlPanel } = await import('../views/control-panel-view.js');

  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'http://127.0.0.1:8855' });
  const requiredIds = [
    'workspace-root', 'ws-main', 'ws-status', 'optional-panels', 'control-panel-pane',
    'toggle-control-panel', 'codebtn', 'terminal-main-output', 'terminal-main-input',
    'terminal-sys-output', 'terminal-sys-input', 'winstrip-trigger', 'winstrip-menu',
    'pvstrip-trigger', 'pvstrip-menu', 'term-reclaim', 'term-read-mode',
    'sys-shell-toggle', 'sys-shell-drawer', 'sys-shell-close', 'files-path',
    'preview-title', 'preview-frame', 'explainer-panel', 'voice-panel',
  ];
  for (const id of requiredIds) {
    const el = doc.register(id, id === 'codebtn' || id === 'toggle-control-panel' ? 'button' : 'div');
    if (['optional-panels', 'control-panel-pane', 'codebtn', 'toggle-control-panel', 'explainer-panel', 'voice-panel', 'sys-shell-drawer', 'winstrip-menu', 'pvstrip-menu', 'term-reclaim'].includes(id)) {
      el.hidden = true;
    }
  }

  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['control-panel'] },
    renderers: { mountXtermTerminal: null, documentRenderer: null },
    moduleLoader: async () => ({}),
    viewLoader: async () => ({ mountControlPanel }),
    socketFactory: (url) => ({ url, closed: false, close() { this.closed = true; } }),
    watchFactory: (url) => createFakeEventSource(url),
  });

  const panel = shell.mountedViews.get('control-panel');
  assert.ok(panel, 'control-panel view mounted');
  assert.equal(panel.active, false);
  assert.equal(panel.frames.frame, null, 'Bifrost not loaded before click');

  // Click #codebtn: code layer opens, Bifrost is NEVER loaded, control-panel stays inactive.
  doc.getElementById('codebtn').click();
  assert.equal(panel.code.isOpen, true, 'code layer opens');
  assert.equal(panel.active, false, 'service panel is NOT activated behind VS Code');
  assert.equal(panel.frames.frame, null, 'Bifrost iframe is NOT created when opening code layer');
  assert.equal(doc.getElementById('optional-panels').hidden, false);
  assert.equal(doc.getElementById('control-panel-pane').hidden, false);
  assert.equal(doc.getElementById('control-panel-pane').classList.contains('cp-code-only'), true);

  // Close code layer: returns directly to workspace, NOT trapped in Bifrost.
  panel.code.close();
  assert.equal(panel.code.isOpen, false);
  assert.equal(panel.active, false);
  assert.equal(panel.frames.frame, null, 'Bifrost never loaded even after closing code layer');
  assert.equal(doc.getElementById('control-panel-pane').hidden, true);
  assert.equal(doc.getElementById('optional-panels').hidden, true);
  assert.equal(doc.getElementById('control-panel-pane').classList.contains('cp-code-only'), false);

  shell.dispose();
});

test('P1-16 (S-29 & S-30): box-capture keeps wide thin inline <svg> formulas (200x16) and prepareSessionTerminal waits on connecting socket without tearing down', async () => {
  const { createFakeDocument, createFakeWindow } = await import('./helpers/fake-dom.mjs');

  // Part A (S-29): captureBox renders wide thin inline SVG (200x16) rather than dropping it via || < 24.
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'http://127.0.0.1:8855' });
  win.NodeFilter = { SHOW_TEXT: 4 };
  win.devicePixelRatio = 1;
  win.getComputedStyle = () => ({ backgroundColor: '#1e1e1e' });
  win.XMLSerializer = class { serializeToString() { return '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="16"></svg>'; } };
  win.URL = { createObjectURL: () => 'blob:svg-test', revokeObjectURL() {} };
  win.Image = class {
    constructor() { this.naturalWidth = 200; this.naturalHeight = 16; }
    set src(_v) { queueMicrotask(() => this.onload?.()); }
  };

  const channels = new Map();
  class FakeBroadcastChannel {
    constructor(name) {
      this.name = name;
      this._listeners = new Set();
      if (!channels.has(name)) channels.set(name, new Set());
      channels.get(name).add(this);
    }
    addEventListener(type, fn) { if (type === 'message') this._listeners.add(fn); }
    removeEventListener(type, fn) { if (type === 'message') this._listeners.delete(fn); }
    postMessage(data) {
      for (const peer of channels.get(this.name) ?? []) {
        if (peer === this) continue;
        for (const fn of [...peer._listeners]) fn({ data });
        peer.onmessage?.({ data });
      }
    }
    close() { channels.get(this.name)?.delete(this); }
  }
  win.BroadcastChannel = FakeBroadcastChannel;

  let drawCalls = 0;
  let capturedImages = null;
  const origCreate = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const node = origCreate(tag);
    if (String(tag).toLowerCase() === 'canvas') {
      node.getContext = () => ({
        scale() {},
        fillRect() {},
        drawImage() { drawCalls += 1; },
      });
      node.toDataURL = () => 'data:image/png;base64,FORMULA_SVG';
    }
    return node;
  };
  doc.createRange = () => ({ selectNodeContents() {}, getClientRects() { return []; } });
  doc.createTreeWalker = () => ({ nextNode() { return null; } });

  const ids = [
    'workspace-root', 'ws-main', 'ws-status', 'optional-panels', 'control-panel-pane',
    'explainer-panel', 'explainer-mount', 'files-pane', 'preview-pane', 'preview-frame',
    'terminal-main-viewport', 'terminal-sys-viewport', 'terminal-main-output', 'terminal-main-input',
    'terminal-sys-output', 'terminal-sys-input', 'winstrip-trigger', 'winstrip-menu',
    'pvstrip-trigger', 'pvstrip-menu', 'term-reclaim', 'term-read-mode',
    'sys-shell-toggle', 'sys-shell-drawer', 'sys-shell-close', 'files-path', 'preview-title',
    'toggle-explainer', 'voice-panel',
  ];
  for (const id of ids) {
    const el = doc.register(id, 'div');
    if (['optional-panels', 'control-panel-pane', 'explainer-panel', 'voice-panel', 'sys-shell-drawer', 'winstrip-menu', 'pvstrip-menu', 'term-reclaim'].includes(id)) {
      el.hidden = true;
    }
    el.getBoundingClientRect = () => ({ left: 0, top: 0, right: 400, bottom: 300, width: 400, height: 300 });
  }
  const explainerPanel = doc.getElementById('explainer-panel');
  explainerPanel.hidden = false;
  const svgEl = doc.createElement('svg');
  svgEl.getBoundingClientRect = () => ({ left: 10, top: 10, right: 210, bottom: 26, width: 200, height: 16 });
  svgEl.cloneNode = () => svgEl;
  explainerPanel.appendChild(svgEl);
  const origQsa = explainerPanel.querySelectorAll.bind(explainerPanel);
  explainerPanel.querySelectorAll = (sel) => String(sel).split(',').flatMap((part) => origQsa(part.trim()));

  const sockets = [];
  const reattachCalls = [];
  const api = createApiClient({
    fetchImpl: async (path, init = {}) => {
      if (path === '/api/sessions/reattach' && init.method === 'POST') {
        reattachCalls.push({ path, body: JSON.parse(init.body), wsStatus: shell.mainTerminal.state.status });
        return jsonResponse({ ok: true, mode: 'switched', i: 2 });
      }
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({ ok: true });
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['explainer'] },
    renderers: { mountXtermTerminal: null, documentRenderer: null },
    moduleLoader: async () => ({}),
    viewLoader: async (name) => {
      if (name === 'explainer') {
        return {
          mountExplainer: () => ({
            setVisible() {},
            dispose() {},
            sendContext(ctx) { capturedImages = ctx.images; return true; },
          }),
        };
      }
      return {};
    },
    socketFactory: (url) => {
      const sock = { url, readyState: 0, closed: false, close() { this.closed = true; }, send() {} };
      sockets.push(sock);
      return sock;
    },
    watchFactory: (url) => createFakeEventSource(url),
  });

  // Trigger Alt+drag box selection over the 200x16 inline SVG formula.
  const boxEvent = { button: 0, altKey: true, pointerType: 'mouse', clientX: 5, clientY: 5, preventDefault() {}, stopPropagation() {} };
  doc.getElementById('ws-main').dispatch('pointerdown', boxEvent);
  const ov = doc.body.children.find((c) => c.className === 'box-sel-ov');
  assert.ok(ov, 'box selection overlay created');
  win.dispatch('pointermove', { clientX: 250, clientY: 60 });
  win.dispatch('pointerup', { clientX: 250, clientY: 60 });
  for (let i = 0; i < 12; i++) await tick();
  assert.equal(drawCalls, 1, 'wide thin 200x16 inline SVG formula was drawn onto capture canvas');
  assert.deepEqual(capturedImages, [{ data: 'data:image/png;base64,FORMULA_SVG', media_type: 'image/png' }]);

  // Part B (S-30): socket is currently in 'connecting' state (sockets[0] has not fired onopen yet).
  assert.equal(shell.mainTerminal.state.status, 'connecting');
  assert.equal(sockets.length, 1);

  // Send a cross-window 'reattach' request over ws-pop while mainTerminal is still 'connecting'.
  const popoutPeer = new FakeBroadcastChannel('ws-pop');
  const replies = [];
  popoutPeer.addEventListener('message', (e) => replies.push(e.data));
  popoutPeer.postMessage({ t: 'reattach', sid: 'sid-s30', rel: 'proj-a', name: 'Proj A' });

  // While socket is still connecting, prepareSessionTerminal MUST wait (not call /api/sessions/reattach yet, not open a 2nd socket).
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(sockets.length, 1, 'connecting socket was NOT torn down or duplicated');
  assert.equal(reattachCalls.length, 0, 'prepareSessionTerminal waited while socket was connecting');

  // Now the connecting socket finishes opening: prepareSessionTerminal unblocks and reattaches.
  sockets[0].readyState = 1;
  sockets[0].onopen?.();
  await new Promise((r) => setTimeout(r, 150));
  assert.equal(sockets.length, 1, 'still only the single original socket');
  assert.equal(reattachCalls.length, 1, 'reattach proceeded once connecting socket opened');
  assert.equal(reattachCalls[0].wsStatus, 'open');
  assert.equal(replies.some((m) => m?.t === 'reattached' && m.sid === 'sid-s30' && m.ok === true), true);

  popoutPeer.close();
  shell.dispose();
});

