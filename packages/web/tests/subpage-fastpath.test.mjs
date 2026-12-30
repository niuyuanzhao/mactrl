import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { createDetachedPanelShell } from '../entries/detached-panel-entry.js';
import { createDetachedExplainerShell } from '../entries/detached-explainer-entry.js';
import { createWorkspaceShell } from '../entries/main-entry.js';
import { createFileBrowser } from '../files/browser.js';
import { createPreviewReloadController } from '../preview/reload.js';
import { createApiClient } from '../shared/api.js';
import { attachHorizontalBarWheel } from '../shared/pointer-ui.js';
import { mountControlPanel } from '../views/control-panel-view.js';
import { mountFilesPreviewView } from '../views/files-preview-view.js';
import {
  createFakeDocument, createFakeEventSource, createFakeTimers, createFakeWebSocket, createFakeWindow, jsonResponse, tick,
} from './helpers/fake-dom.mjs';

const settle = async (n = 8) => { for (let i = 0; i < n; i++) await tick(); };

function makeFakeBroadcastChannelClass() {
  const channels = new Map();
  return class FakeBroadcastChannel {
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
      }
    }
    close() { channels.get(this.name)?.delete(this); }
  };
}

function instrumentScriptLoads(doc, win) {
  const scripts = [];
  const origAppend = doc.head.appendChild.bind(doc.head);
  doc.head.appendChild = (node) => {
    const out = origAppend(node);
    if (node.tagName === 'SCRIPT') {
      scripts.push(node.src);
      queueMicrotask(() => {
        if (node.src.includes('markdown-it')) win.markdownit = () => ({ render: (s) => s, parse: () => [], inline: { ruler: { before() {}, after() {}, push() {} } }, block: { ruler: { before() {}, after() {}, push() {} } }, core: { ruler: { push() {} } } });
        if (node.src.includes('katex')) win.katex = { renderToString: (s) => s };
        if (node.src.includes('mathsplit')) win.MathSplit = { split: (s) => [s] };
        if (node.src.includes('xterm.js')) win.Terminal = function FakeTerm() {};
        if (node.src.includes('addon-fit')) win.FitAddon = { FitAddon: function FakeFit() {} };
        if (node.src.includes('addon-unicode11')) win.Unicode11Addon = { Unicode11Addon: function FakeUni() {} };
        if (node.src.includes('addon-web-links')) win.WebLinksAddon = { WebLinksAddon: function FakeLinks() {} };
        if (node.src.includes('addon-webgl')) win.WebglAddon = { WebglAddon: function FakeWebgl() {} };
        node.dispatch('load');
      });
    }
    return out;
  };
  return scripts;
}

const stripComments = (src) => src.replace(/\/\/[^\n]*/g, '').replace(/\/\*[\s\S]*?\*\//g, '');

test('detached entries never import unrelated feature modules or reference /api/read/watch or xterm.js', async () => {
  const panelCode = stripComments(await readFile(new URL('../entries/detached-panel-entry.js', import.meta.url), 'utf8'));
  assert.doesNotMatch(panelCode, /from\s+['"]\.\.\/(terminal|files|preview|translate|explainer|voice)\//);
  assert.doesNotMatch(panelCode, /\/api\/read\/watch/);
  assert.doesNotMatch(panelCode, /xterm\.js/);

  const explainCode = stripComments(await readFile(new URL('../entries/detached-explainer-entry.js', import.meta.url), 'utf8'));
  assert.doesNotMatch(explainCode, /from\s+['"]\.\.\/(terminal|files|preview|translate|control-panel|voice)\//);
  assert.doesNotMatch(explainCode, /\/api\/read\/watch/);
  assert.doesNotMatch(explainCode, /xterm\.js/);
});

test('detached-panel-entry boots ?win=svc with inline __CAPABILITIES__, stamped CSS, zero EventSource/xterm, and activates ?v= tab', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
  win.location.search = '?win=svc&v=hosts';
  win.location.href = 'https://host.example:8853/?win=svc&v=hosts';
  win.__CAPABILITIES__ = { bundles: ['control-panel'], version: '1.0' };
  win.__ASSET_URLS = { 'control-panel.css': '/static/control-panel/control-panel.css?v=12345' };
  win.BroadcastChannel = makeFakeBroadcastChannelClass();
  for (const id of ['optional-panels', 'control-panel-pane', 'window-retired', 'ws-toast']) {
    const el = doc.register(id, 'div');
    el.hidden = true;
  }
  doc.register('window-continue', 'button');

  const scripts = instrumentScriptLoads(doc, win);
  const paths = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      paths.push(String(path));
      if (path === '/api/hosts' || path === '/api/hosts/stats') return jsonResponse({ hosts: [] });
      if (path === '/api/vpnbox/status') return jsonResponse({ tunnels: [] });
      return jsonResponse({});
    },
  });

  const origEventSource = globalThis.EventSource;
  const eventSources = [];
  globalThis.EventSource = class GuardEventSource {
    constructor(url) { eventSources.push(url); throw new Error(`unexpected EventSource ${url}`); }
  };
  t.after(() => { globalThis.EventSource = origEventSource; });

  const shell = await createDetachedPanelShell({ document: doc, window: win, api });
  t.after(() => shell.dispose());
  await settle();

  assert.equal(eventSources.length, 0, 'never opens /api/read/watch or any EventSource');
  assert.equal(scripts.length, 0, 'never loads xterm or document vendor scripts');
  assert.equal(paths.includes('/api/capabilities'), false, 'uses inline window.__CAPABILITIES__');
  assert.equal(doc.body.classList.contains('win'), true);
  assert.equal(doc.body.classList.contains('ws-service-window'), true);
  assert.equal(shell.panel.active, true);
  assert.equal(shell.panel.view, 'hosts');
  assert.equal(doc.title, '服务 · 主机');
  const cssLink = doc.head.querySelector('link[data-control-panel-css]');
  assert.equal(cssLink.getAttribute('href'), '/static/control-panel/control-panel.css?v=12345');
  assert.equal(paths.includes('/api/hosts'), true, 'requested lazy hosts subview hydrated');
});

test('detached-panel-entry boots ?win=code directly into code-server overlay without loading Bifrost', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
  win.location.search = '?win=code';
  win.location.href = 'https://host.example:8853/?win=code';
  win.__CAPABILITIES__ = { bundles: ['control-panel'], version: '1.0' };
  win.BroadcastChannel = makeFakeBroadcastChannelClass();
  for (const id of ['optional-panels', 'control-panel-pane', 'window-retired', 'ws-toast']) {
    const el = doc.register(id, 'div');
    el.hidden = true;
  }
  doc.register('window-continue', 'button');

  const paths = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      paths.push(String(path));
      return jsonResponse({});
    },
  });

  const shell = await createDetachedPanelShell({ document: doc, window: win, api });
  t.after(() => shell.dispose());
  await settle();

  assert.equal(doc.body.classList.contains('win'), true);
  assert.equal(doc.body.classList.contains('win-code'), true);
  assert.equal(doc.body.classList.contains('ws-code-window'), true);
  assert.equal(shell.panel.code.isOpen, true);
  assert.equal(shell.panel.frames.frame, null, 'Bifrost iframe is never loaded for ?win=code');
  assert.equal(shell.panel.pages.size, 0, 'zero self-drawn subviews loaded for ?win=code');
  assert.equal(paths.includes('/api/capabilities'), false);
});

test('detached-explainer-entry boots ?win=explain with document renderers only (zero xterm, zero /api/read/watch)', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
  win.location.search = '?win=explain';
  win.location.href = 'https://host.example:8853/?win=explain';
  win.__CAPABILITIES__ = { bundles: ['explainer'], version: '1.0' };
  win.__ASSET_URLS = {
    'markdown-it.min.js': '/static/vendor/dist/markdown-it.min.js?v=101',
    'katex.min.js': '/static/vendor/dist/katex.min.js?v=102',
    'mathsplit.min.js': '/static/vendor/dist/mathsplit.min.js?v=103',
    'katex.min.css': '/static/vendor/dist/katex.min.css?v=104',
  };
  win.BroadcastChannel = makeFakeBroadcastChannelClass();
  for (const id of ['explainer-panel', 'explainer-mount', 'window-retired', 'ws-toast']) {
    const el = doc.register(id, 'div');
    el.hidden = true;
  }
  doc.register('window-continue', 'button');

  const scripts = instrumentScriptLoads(doc, win);
  const paths = [];
  const watches = [];
  const sockets = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      paths.push(String(path));
      if (path.startsWith('/api/explain/')) return jsonResponse({ events: [], jobs: [], total: 0, offset: 0 });
      return jsonResponse({});
    },
  });

  const shell = await createDetachedExplainerShell({
    document: doc,
    window: win,
    api,
    watchFactory: (url) => { const s = createFakeEventSource(url); watches.push(url); return s; },
    explainerSocketFactory: (url) => { const s = createFakeWebSocket(url); sockets.push(url); return s; },
  });
  t.after(() => shell.dispose());
  await settle();

  assert.equal(paths.includes('/api/capabilities'), false, 'uses inline window.__CAPABILITIES__');
  assert.equal(watches.some((u) => u.includes('/api/read/watch')), false, 'never opens /api/read/watch');
  assert.equal(scripts.some((u) => u.includes('xterm') || u.includes('addon-')), false, 'never loads xterm scripts');
  assert.deepEqual(scripts.sort(), [
    '/static/vendor/dist/katex.min.js?v=102',
    '/static/vendor/dist/markdown-it.min.js?v=101',
    '/static/vendor/dist/mathsplit.min.js?v=103',
  ]);
  const katexLink = doc.head.querySelector('link[href^="/static/vendor/dist/katex.min.css"]');
  assert.equal(katexLink.href, '/static/vendor/dist/katex.min.css?v=104');
  assert.equal(doc.body.classList.contains('win-explain'), true);
  assert.equal(doc.body.classList.contains('ws-explainer-window'), true);
  assert.equal(doc.getElementById('explainer-panel').hidden, false);
  assert.ok(doc.getElementById('exdock'), '#exdock mounted in detached explainer header');
});

test('main-entry on ?pop=1 skips xterm scripts, resolves vendor URLs via __ASSET_URLS, and uses inline __CAPABILITIES__', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
  win.location.search = '?pop=1';
  win.location.href = 'https://host.example:8853/?pop=1';
  win.__CAPABILITIES__ = { bundles: [] };
  win.__ASSET_URLS = {
    'markdown-it.min.js': '/static/vendor/dist/markdown-it.min.js?v=201',
    'katex.min.js': '/static/vendor/dist/katex.min.js?v=202',
    'mathsplit.min.js': '/static/vendor/dist/mathsplit.min.js?v=203',
    'katex.min.css': '/static/vendor/dist/katex.min.css?v=204',
    'pdf_viewer.css': '/static/vendor/dist/pdf_viewer.css?v=205',
  };
  for (const id of ['workspace-root', 'ws-main', 'files-pane', 'preview-pane', 'pvstrip', 'pvstrip-menu']) {
    doc.register(id, 'div');
  }
  const scripts = instrumentScriptLoads(doc, win);
  const paths = [];
  const watches = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      paths.push(String(path));
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    socketFactory: () => assert.fail('?pop=1 must not open terminal WebSockets'),
    watchFactory: (url) => { const s = createFakeEventSource(url); watches.push(url); return s; },
  });
  t.after(() => shell.dispose());
  await settle();

  assert.equal(paths.includes('/api/capabilities'), false, 'uses inline window.__CAPABILITIES__');
  assert.equal(scripts.some((u) => u.includes('xterm') || u.includes('addon-')), false, '?pop=1 never loads xterm scripts');
  assert.deepEqual(scripts.sort(), [
    '/static/vendor/dist/katex.min.js?v=202',
    '/static/vendor/dist/markdown-it.min.js?v=201',
    '/static/vendor/dist/mathsplit.min.js?v=203',
  ]);
  assert.deepEqual(watches, ['/api/read/watch'], '?pop=1 still watches reading sync');
  const katexCss = doc.head.querySelector('link[href^="/static/vendor/dist/katex.min.css"]');
  const pdfCss = doc.head.querySelector('link[href^="/static/vendor/dist/pdf_viewer.css"]');
  assert.equal(katexCss.href, '/static/vendor/dist/katex.min.css?v=204');
  assert.equal(pdfCss.href, '/static/vendor/dist/pdf_viewer.css?v=205');
});

test('detached panel and explainer entries never open the reading watch or terminal sockets', async (t) => {
  const original = { EventSource: globalThis.EventSource, WebSocket: globalThis.WebSocket };
  t.after(() => Object.assign(globalThis, original));
  const opened = [];
  globalThis.EventSource = function (url) { opened.push(url); return createFakeEventSource(url); };
  globalThis.WebSocket = function (url) { opened.push(url); return createFakeWebSocket(url); };

  for (const kind of ['svc', 'code', 'explain']) {
    const doc = createFakeDocument();
    const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
    win.location.search = `?win=${kind}`;
    win.location.href += win.location.search;
    win.__CAPABILITIES__ = { bundles: ['control-panel', 'explainer'] };
    win.EventSource = globalThis.EventSource;
    win.WebSocket = globalThis.WebSocket;
    for (const id of ['optional-panels', 'control-panel-pane', 'explainer-panel']) doc.register(id);
    const api = createApiClient({ fetchImpl: async () => jsonResponse({}) });
    const options = { document: doc, window: win, api };
    const shell = kind === 'explain'
      ? await createDetachedExplainerShell({ ...options, loadRenderers: false })
      : await createDetachedPanelShell(options);
    t.after(() => shell.dispose());
    assert.ok(kind === 'explain' ? shell.explainer : shell.panel, `?win=${kind} mounts its panel`);
    const expected = kind === 'explain' ? ['wss://host.example:8853/ws/explain', '/api/compute/watch'] : [];
    assert.deepEqual(opened.splice(0), expected, `?win=${kind} opens only its own connections`);
  }
});

test('main-entry defers sysTermView mount until sys-shell drawer opens', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'http://127.0.0.1:8855' });
  win.__CAPABILITIES__ = { bundles: [] };
  for (const id of ['workspace-root', 'ws-main', 'terminal-main-viewport', 'terminal-sys-viewport', 'sys-shell-drawer', 'sys-shell-toggle', 'terminal-pane']) {
    const el = doc.register(id, 'div');
    if (id === 'sys-shell-drawer') el.hidden = true;
  }
  let xtermMounts = 0;
  const api = createApiClient({ fetchImpl: async () => jsonResponse({}) });
  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    renderers: {
      mountXtermTerminal: () => {
        xtermMounts += 1;
        return { term: { write() {}, reset() {}, focus() {}, dispose() {}, cols: 80, rows: 24, onData: () => ({ dispose() {} }), attachCustomKeyEventHandler() {} }, fitAddon: { fit() {} }, dispose() {} };
      },
    },
    socketFactory: (url) => createFakeWebSocket(url),
    watchFactory: (url) => createFakeEventSource(url),
  });
  t.after(() => shell.dispose());

  assert.equal(shell.mountedViews.has('terminal-main'), true);
  assert.equal(shell.mountedViews.has('terminal-sys'), false, 'sysTermView not mounted at boot');
  assert.equal(xtermMounts, 1, 'only 1 xterm mounted at boot');

  shell.setSysShellOpen(true, { explicitGesture: true });
  assert.equal(shell.mountedViews.has('terminal-sys'), true, 'sysTermView mounted on drawer open');
  assert.equal(xtermMounts, 2, '2nd xterm mounted lazily');
});

test('control-panel-view lazily loads self-rendered subviews only on first tab visit', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
  win.__ASSET_URLS = { 'control-panel.css': '/static/control-panel/control-panel.css?v=99' };
  const container = doc.createElement('section');
  doc.body.appendChild(container);
  const loaded = [];
  const makeStubPage = (id) => (kit) => {
    const root = kit.el('div', `stub-${id}`);
    let opens = 0;
    return {
      root,
      get opens() { return opens; },
      open() { opens += 1; },
      close() {},
      refresh() {},
      dispose() { root.remove?.(); },
    };
  };
  const pageLoaders = Object.fromEntries(['models', 'perf', 'policy', 'hosts', 'claude', 'memory'].map((id) => [
    id,
    async () => {
      loaded.push(id);
      return makeStubPage(id);
    },
  ]));
  const api = createApiClient({ fetchImpl: async () => jsonResponse({}) });
  const panel = mountControlPanel({ container, api, document: doc, window: win, pageLoaders });
  t.after(() => panel.dispose());

  assert.deepEqual(loaded, [], 'zero subview modules loaded at mount');
  assert.equal(panel.pages.size, 0);
  assert.equal(doc.head.querySelector('link[data-control-panel-css]').getAttribute('href'), '/static/control-panel/control-panel.css?v=99');

  panel.activate();
  assert.deepEqual(loaded, [], 'default iframe tab loads zero self-rendered subview modules');

  panel.show('perf');
  await settle(4);
  assert.deepEqual(loaded, ['perf']);
  assert.equal(panel.pages.get('perf').opens, 1);

  panel.show('models');
  await settle(4);
  assert.deepEqual(loaded, ['perf', 'models']);
  assert.equal(panel.pages.get('models').opens, 1);
  assert.equal(panel.pages.size, 2);
});

test('files-preview-view pauses directory polling when body has pop-files-off or files-off', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const timers = createFakeTimers();
  timers.install();
  t.after(() => timers.uninstall());

  let fetches = 0;
  const api = createApiClient({
    fetchImpl: async () => {
      fetches += 1;
      return jsonResponse({ items: [] });
    },
  });
  const browser = createFileBrowser({ api });
  const view = mountFilesPreviewView({
    filesContainer: doc.register('files-pane'),
    previewContainer: doc.register('preview-pane'),
    browser,
    openFiles: { state: {}, open: async () => ({ ok: true }) },
    reloader: createPreviewReloadController(),
    document: doc,
    window: win,
  });
  t.after(() => view.dispose());

  await browser.loadDir('');
  assert.equal(fetches, 1, 'initial directory load');

  doc.body.classList.add('pop-files-off');
  timers.advance(15000);
  await settle(4);
  assert.equal(fetches, 1, 'no /api/files poll while pop-files-off is active');

  doc.body.classList.remove('pop-files-off');
  timers.advance(5000);
  await settle(4);
  assert.equal(fetches, 2, 'resumes /api/files polling once files pane is visible again');
});

  // Verify keyed reconciliation + menu-toggle short-circuit in main-entry winstrip,
  // and bind-once #expop (never double-wired across openDetachedBus + mountOptionalView).
  test('winstrip menu toggle reuses DOM nodes without rebuilding and #expop is bound once', async (t) => {
    const doc = createFakeDocument();
    const win = createFakeWindow({ document: doc, origin: 'https://host.example:8853' });
    win.BroadcastChannel = makeFakeBroadcastChannelClass();
    win.__CAPABILITIES__ = { bundles: ['explainer'] };
    for (const [id, tag, extra] of [
      ['workspace-root', 'div'], ['ws-main', 'div'], ['winstrip-trigger', 'button'],
      ['winstrip', 'nav'], ['winstrip-menu', 'div', { hidden: true }],
      ['terminal-main-viewport', 'div'], ['explainer-panel', 'div'], ['explainer-mount', 'div'],
      ['toggle-explainer', 'button'],
    ]) doc.register(id, tag, extra);
    let pops = 0;
    win.open = () => { pops += 1; return { closed: false, location: { replace() {} }, close() {} }; };
    const api = createApiClient({
      fetchImpl: async (path) => {
        if (path === '/api/tmux/windows') {
          return jsonResponse({
            ok: true,
            ws: [
              { i: 0, name: 'menu', launcher: true },
              { i: 1, name: 'dev', active: true, bell: false },
              { i: 2, name: 'run', active: false, bell: true },
            ],
          });
        }
        return jsonResponse({});
      },
    });
    const shell = await createWorkspaceShell({
      document: doc, window: win, api, renderers: {},
      socketFactory: (u) => createFakeWebSocket(u),
      watchFactory: (u) => createFakeEventSource(u),
    });
    t.after(() => shell.dispose());
    await settle();
    const strip = doc.getElementById('winstrip');
    const firstDevBtn = strip.querySelector('button[data-win-index="1"]');
    assert.ok(firstDevBtn);
    shell.windowStrip.openMenu();
    shell.windowStrip.closeMenu();
    assert.equal(strip.querySelector('button[data-win-index="1"]'), firstDevBtn, 'menu toggle preserves strip button node identity');
    const explainer = shell.mountedViews.get('explainer');
    assert.ok(explainer);
    doc.getElementById('toggle-explainer').click();
    await settle();
    assert.equal(doc.getElementById('explainer-panel').hidden, false);
    const expop = doc.getElementById('expop');
    assert.ok(expop);
    expop.click();
    assert.equal(pops, 1, '#expop is bound once and opens exactly one detached window');
  });

  test('attachHorizontalBarWheel binds directly to matching bars without registering a document-level wheel listener', () => {
  const doc = createFakeDocument();
  const bar = doc.createElement('nav');
  bar.className = 'ws-strip';
  bar.scrollWidth = 600;
  bar.clientWidth = 200;
  doc.body.appendChild(bar);

  const detach = attachHorizontalBarWheel(doc, '.ws-strip');
  assert.equal(doc.listenerCount('wheel'), 0, 'no document-level non-passive wheel listener');
  assert.equal(bar.listenerCount('wheel'), 1, 'wheel listener bound directly to horizontal bar');

  let prevented = false;
  bar.dispatch('wheel', { target: bar, deltaX: 0, deltaY: 25, deltaMode: 0, preventDefault() { prevented = true; } });
  assert.equal(bar.scrollLeft, 25);
  assert.equal(prevented, true);

  detach();
  assert.equal(bar.listenerCount('wheel'), 0);
});

test('attachHorizontalBarWheel skips subtree querySelectorAll inside hot terminal/math containers and on leaf/text mutations', () => {
  const doc = createFakeDocument();
  let observerCb = null;
  doc.defaultView = {
    MutationObserver: class {
      constructor(cb) { observerCb = cb; }
      observe() {}
      disconnect() {}
    },
  };
  const mathLayer = doc.createElement('div');
  mathLayer.className = 'ws-math-layer';
  doc.body.appendChild(mathLayer);

  const detach = attachHorizontalBarWheel(doc, '.ws-strip');
  assert.equal(typeof observerCb, 'function');

  let qsaCalls = 0;
  const mathBox = doc.createElement('div');
  mathBox.appendChild(doc.createElement('span'));
  mathBox.querySelectorAll = () => { qsaCalls += 1; return []; };
  const leafSpan = doc.createElement('span');
  leafSpan.querySelectorAll = () => { qsaCalls += 1; return []; };
  const textNode = { nodeType: 3, querySelectorAll() { qsaCalls += 1; return []; } };

  observerCb([
    { target: mathLayer, addedNodes: [mathBox], removedNodes: [] },
    { target: doc.body, addedNodes: [leafSpan, textNode], removedNodes: [] },
  ]);
  assert.equal(qsaCalls, 0, 'hot math layer subtrees, leaf nodes, and text nodes must not trigger querySelectorAll');

  // Dynamic toolbar added outside hot containers is still bound and disconnected cleanly.
  const host = doc.createElement('header');
  const dynBar = doc.createElement('nav');
  dynBar.className = 'ws-strip';
  host.appendChild(dynBar);
  doc.body.appendChild(host);
  observerCb([{ target: doc.body, addedNodes: [host], removedNodes: [] }]);
  assert.equal(dynBar.listenerCount('wheel'), 1);

  host.remove();
  observerCb([{ target: doc.body, addedNodes: [], removedNodes: [host] }]);
  assert.equal(dynBar.listenerCount('wheel'), 0);

  detach();
});
