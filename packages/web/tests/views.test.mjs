import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createTerminalSession } from '../terminal/session.js';
import { createReadModeFocusGuard } from '../terminal/input.js';
import { createFileBrowser } from '../files/browser.js';
import { createOpenFilesController } from '../preview/open-files.js';
import { createPreviewReloadController } from '../preview/reload.js';
import { createReadingSync } from '../preview/reading.js';
import { createExplainerController, createExplainScroller } from '../explainer/panel.js';
import { createWorkspaceShell } from '../entries/main-entry.js';
import { mountTerminalView } from '../views/terminal-view.js';
import { mountFilesPreviewView, renderSanitizedMarkdown } from '../views/files-preview-view.js';
import { mountTranslateView } from '../views/translate-view.js';
import { mountExplainerView } from '../views/explainer-view.js';
import { createLayoutStudio } from '../views/layout-studio.js';
import { createFakeDocument as createSharedFakeDocument, createFakeWindow } from './helpers/fake-dom.mjs';

const tick = () => new Promise((resolve) => setImmediate(resolve));
const jsonResponse = (body, status = 200) => new Response(JSON.stringify(body), { status });

function createFakeClassList() {
  const classes = new Set();
  return {
    add(...names) { for (const n of names) if (n) classes.add(n); },
    remove(...names) { for (const n of names) classes.delete(n); },
    contains(name) { return classes.has(name); },
    toggle(name, force) {
      const next = force === undefined ? !classes.has(name) : Boolean(force);
      if (next) classes.add(name);
      else classes.delete(name);
      return next;
    },
    toArray() { return [...classes]; },
  };
}

function createFakeNode(tagName, ownerDocument) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  let innerHTMLWrites = 0;
  let innerHTMLValue = '';
  let textContentValue = '';
  const classList = createFakeClassList();

  const node = {
    tagName: tagName.toUpperCase(),
    ownerDocument,
    parentNode: null,
    children,
    id: '',
    hidden: false,
    disabled: false,
    readOnly: false,
    checked: false,
    value: '',
    files: [],
    scrollTop: 0,
    clientHeight: 400,
    scrollHeight: 600,
    blurred: 0,
    clicked: 0,
    classList,
    dataset: {},
    style: {},
    contentWindow: null,
    get firstChild() { return children[0] ?? null; },
    get className() { return classList.toArray().join(' '); },
    set className(val) {
      for (const existing of classList.toArray()) classList.remove(existing);
      for (const token of String(val ?? '').split(/\s+/)) {
        if (token) classList.add(token);
      }
    },
    get textContent() { return textContentValue; },
    set textContent(val) {
      textContentValue = String(val ?? '');
    },
    get innerHTML() { return innerHTMLValue; },
    set innerHTML(val) {
      innerHTMLWrites++;
      innerHTMLValue = String(val ?? '');
    },
    get innerHTMLWrites() { return innerHTMLWrites; },
    setAttribute(name, value) {
      const str = String(value);
      attrs.set(name, str);
      if (name === 'id') node.id = str;
    },
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = node;
      children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx >= 0) {
        children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
    replaceChildren(...next) {
      for (const existing of children.splice(0)) existing.parentNode = null;
      for (const item of next) node.appendChild(item);
    },
    append(...items) {
      for (const item of items) {
        node.appendChild(typeof item === 'string' ? ownerDocument.createTextNode?.(item) ?? createFakeNode('#text', ownerDocument) : item);
      }
    },
    remove() {
      if (node.parentNode) node.parentNode.removeChild(node);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      const evt = { defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...event };
      for (const fn of [...(listeners.get(type) ?? [])]) fn(evt);
      return evt;
    },
    listenerCount(type) {
      if (type !== undefined) return listeners.get(type)?.size ?? 0;
      let total = 0;
      for (const set of listeners.values()) total += set.size;
      return total;
    },
    blur() { node.blurred++; },
    click() {
      node.clicked++;
      node.dispatch('click');
    },
  };
  return node;
}

function createFakeDocument({ visibilityState = 'visible' } = {}) {
  const byId = new Map();
  const doc = {
    visibilityState,
    createElement(tag) {
      return createFakeNode(tag, doc);
    },
    register(id, tag = 'div', extra = {}) {
      const node = createFakeNode(tag, doc);
      node.id = id;
      Object.assign(node, extra);
      byId.set(id, node);
      return node;
    },
    getElementById(id) {
      return byId.get(id) ?? null;
    },
  };
  return doc;
}

function findAll(root, predicate) {
  const out = [];
  const stack = [root];
  while (stack.length > 0) {
    const cur = stack.shift();
    if (!cur) continue;
    if (predicate(cur)) out.push(cur);
    for (const child of cur.children ?? []) stack.push(child);
  }
  return out;
}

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
      for (const fn of [...(listeners.get(type) ?? [])]) fn({ type, ...payload });
    },
    close() {
      source.closed = true;
      source.readyState = 2;
    },
  };
  return source;
}

test('Layout Studio reorders through pointer and keyboard, with cancellation and retained grip focus', (t) => {
  const doc = createSharedFakeDocument();
  const win = doc.defaultView = createFakeWindow({ document: doc });
  const studio = createLayoutStudio({ document: doc });
  t.after(() => studio.dispose());
  studio.open();
  const stage = doc.querySelector('[data-group="main"]');
  const order = () => stage.children.map((card) => card.dataset.pane);
  const grip = (pane) => stage.querySelector(`[data-pane="${pane}"] .ls-grip`);
  const initial = order();
  const moved = ['term', 'explain', 'files', 'preview'];
  for (const card of stage.children) {
    card.getBoundingClientRect = () => ({ left: order().indexOf(card.dataset.pane) * 100, width: 100 });
  }
  const start = () => stage.dispatch('pointerdown', { target: grip('files'), pointerId: 1, button: 0, clientX: 50 });
  const input = stage.querySelector('[data-default-open="files"]');
  assert.equal(stage.dispatch('pointerdown', { target: input, pointerId: 1, clientX: 50 }).defaultPrevented, false);
  win.dispatch('pointermove', { pointerId: 1, clientX: 260 });
  assert.deepEqual(order(), initial);

  grip('files').focus();
  assert.equal(start().defaultPrevented, true);
  win.dispatch('pointermove', { pointerId: 1, clientX: 260 });
  assert.deepEqual(order(), moved);
  assert.equal(grip('files').closest('.ls-card').classList.contains('is-dragging'), true);
  const escape = stage.dispatch('keydown', { target: grip('files'), key: 'Escape' });
  assert.equal(escape.defaultPrevented, true);
  doc.dispatch('keydown', escape);
  assert.equal(studio.isOpen(), true);
  assert.deepEqual(order(), initial);
  assert.deepEqual(studio.getDraft().layout.main_order, initial);
  assert.equal(doc.activeElement, grip('files'));

  start();
  win.dispatch('pointermove', { pointerId: 1, clientX: 260 });
  win.dispatch('pointerup', { pointerId: 1, clientX: 260 });
  assert.deepEqual(studio.getDraft().layout.main_order, moved);
  assert.equal(stage.querySelector('.is-dragging'), null);
  stage.dispatch('keydown', { target: grip('files'), key: 'ArrowLeft' });
  assert.deepEqual(studio.getDraft().layout.main_order, ['term', 'files', 'explain', 'preview']);
  assert.equal(doc.activeElement, grip('files'));
});

test('Layout Studio ignores both success and rejection from a closed save session', async (t) => {
  const doc = createSharedFakeDocument();
  const writes = [];
  const notifications = [];
  let rev = 7;
  const studio = createLayoutStudio({
    document: doc,
    getSaved: () => ({ rev }),
    onSave: (prefs, expectedRev, isCurrent) => new Promise((resolve, reject) => writes.push({ prefs, expectedRev, isCurrent, resolve, reject })),
    notify: (message) => notifications.push(message),
  });
  t.after(() => studio.dispose());
  const modal = doc.getElementById('layout-studio');
  const save = modal.querySelector('[data-action="save"]');
  const status = modal.querySelector('.ls-status');
  studio.open();
  modal.querySelector('[data-pane="term"] [data-move="1"]').click();
  save.click();
  assert.equal(save.disabled, true);
  assert.equal(writes[0].isCurrent(), true);
  studio.close();
  assert.equal(writes[0].isCurrent(), false);
  rev = 8;
  studio.open();
  modal.querySelector('[data-pane="files"] [data-move="1"]').click();
  const replacement = studio.getDraft();
  assert.notDeepEqual(replacement, writes[0].prefs);
  save.click();
  assert.equal(writes[1].expectedRev, 8);
  const currentStatus = status.textContent;

  writes[0].resolve({ ok: true, prefs: writes[0].prefs, rev: 8 });
  await tick();
  assert.equal(modal.hidden, false);
  assert.equal(save.disabled, true);
  assert.equal(status.textContent, currentStatus);
  assert.deepEqual(studio.getDraft(), replacement);
  assert.deepEqual(notifications, []);

  studio.close();
  writes[1].reject(new Error('obsolete save failed'));
  await tick();
  assert.equal(modal.hidden, true);
  assert.equal(status.hidden, true);
  studio.open();
  save.click();
  writes[2].resolve({ ok: true, rev: 9 });
  await tick();
  assert.equal(modal.hidden, true);
  assert.equal(notifications.length, 1);
});

test('mountTerminalView supports xtermFactory mount, fallback buffer, Read Mode, OSC-52 clipboard, 4409 reclaim, and clean dispose', async () => {
  const doc = createFakeDocument();
  const sockets = [];
  const sent = [];
  const resized = [];
  const copied = [];

  const session = createTerminalSession({
    wsUrl: '/ws',
    socketFactory(url) {
      const sock = { url, closed: false, close() { this.closed = true; } };
      sockets.push(sock);
      return sock;
    },
    onData: (chunk) => view.writeOutput(chunk),
    onStateChange: (state) => view.render(state),
  });

  // 1. xtermFactory path
  const xtermHost = doc.createElement('div');
  const xtermWrites = [];
  let xtermDisposed = 0;
  let xtermReadOnly = false;
  let capturedXtermCallbacks = null;
  const guardInput = doc.createElement('textarea');
  const guard = createReadModeFocusGuard({ textareas: [guardInput] });

  const view = mountTerminalView({
    container: xtermHost,
    session,
    inputGuard: guard,
    clipboardWriter: (text) => copied.push(text),
    onSendInput: (data) => sent.push(data),
    onSendResize: (dims) => resized.push(dims),
    xtermFactory: (opts) => {
      capturedXtermCallbacks = opts;
      return {
        write(data) { xtermWrites.push(data); },
        dumpText() { return xtermWrites.join(''); },
        setReadOnly(flag) { xtermReadOnly = flag; },
        dispose() { xtermDisposed++; },
      };
    },
    document: doc,
  });

  assert.equal(view.usingXterm, true);
  session.connect();
  sockets[0].onopen();
  assert.equal(view.elements.statusEl.textContent, 'Connected');
  assert.equal(view.elements.statusEl.classList.contains('is-active'), true);

  // Keystrokes and resize route through session hooks
  capturedXtermCallbacks.onData('ls -la\r');
  capturedXtermCallbacks.onResize({ rows: 40, cols: 120 });
  assert.deepEqual(sent, ['ls -la\r']);
  assert.deepEqual(resized, [{ rows: 40, cols: 120 }]);

  // Output with OSC-52 sequence strips sequence and writes decoded UTF-8 to clipboard
  const b64 = Buffer.from('copied-secret', 'utf8').toString('base64');
  sockets[0].onmessage({ data: `hello \x1b]52;c;${b64}\x07world` });
  assert.deepEqual(xtermWrites, ['hello world']);
  assert.deepEqual(copied, ['copied-secret']);
  assert.equal(view.dumpText(), 'hello world');

  // Read-Mode toggle locks inputGuard + xterm textarea read-only (keyboard suppressed), but legacy
  // read mode is not read-only: data from physical keys / key bar still reaches the PTY.
  view.elements.readModeBtn.click();
  assert.equal(view.readMode, true);
  assert.equal(xtermReadOnly, true);
  assert.equal(guardInput.readOnly, true);
  assert.equal(view.elements.composerInput.readOnly, true);
  capturedXtermCallbacks.onData('\x1b[A');
  assert.deepEqual(sent, ['ls -la\r', '\x1b[A']);
  sent.pop();

  // Leaving Read Mode restores writability
  view.elements.readModeBtn.click();
  assert.equal(view.readMode, false);
  assert.equal(xtermReadOnly, false);
  assert.equal(guardInput.readOnly, false);

  // 4409 eviction reveals Reclaim button AND centered passive disconnect notice; clicking the notice MUST NOT reconnect
  assert.equal(view.elements.disconnectNotice.hidden, true);
  sockets[0].onclose({ code: 4409 });
  assert.equal(view.elements.statusEl.textContent, 'Evicted');
  assert.equal(view.elements.statusEl.classList.contains('is-alert'), true);
  assert.equal(view.elements.reclaimBtn.hidden, false);
  assert.equal(view.elements.disconnectNotice.hidden, false);
  assert.equal(view.elements.disconnectNotice.classList.contains('is-alert'), false);
  const card = view.elements.disconnectNotice.children[0];
  assert.match(card.children[0].textContent, /已断开/);
  view.elements.disconnectNotice.click();
  card.click();
  assert.equal(sockets.length, 1, 'clicking the centered disconnect overlay must never reconnect');
  view.elements.reclaimBtn.click();
  assert.equal(sockets.length, 2);
  assert.equal(sockets[1].url, '/ws');
  assert.equal(view.elements.disconnectNotice.hidden, true, 'connecting/open hides disconnect overlay');

  // Auth expiry switches overlay into alert tone and never reconnects on click
  sockets[1].onclose({ code: 4401 });
  assert.equal(view.elements.disconnectNotice.hidden, false);
  assert.equal(view.elements.disconnectNotice.classList.contains('is-alert'), true);
  view.elements.disconnectNotice.click();
  assert.equal(sockets.length, 2);

  view.dispose();
  assert.equal(view.disposed, true);
  assert.equal(xtermDisposed, 1);
  assert.equal(view.elements.reclaimBtn.listenerCount(), 0);
  assert.equal(view.elements.readModeBtn.listenerCount(), 0);
  assert.equal(xtermHost.children.length, 0);

  // 2. Fallback <pre> path without xtermFactory
  const fallbackHost = doc.createElement('div');
  const fbSession = createTerminalSession({
    wsUrl: '/ws',
    socketFactory: (url) => ({ url, close() {} }),
  });
  const fbView = mountTerminalView({
    container: fallbackHost,
    session: fbSession,
    onSendInput: (data) => sent.push(data),
    document: doc,
  });
  assert.equal(fbView.usingXterm, false);
  fbView.writeOutput('<script>alert(1)</script>\nline2');
  assert.equal(fbView.elements.preOutput.textContent, '<script>alert(1)</script>\nline2');
  assert.equal(fbView.elements.preOutput.innerHTMLWrites, 0);
  fbView.elements.composerInput.value = 'pwd';
  fbView.elements.composerForm.dispatch('submit');
  assert.equal(sent.at(-1), 'pwd\r');
  fbView.elements.composerInput.value = 'echo hi\r';
  fbView.elements.composerForm.dispatch('submit');
  assert.equal(sent.at(-1), 'echo hi\r');
  fbView.dispose();
});

test('mountFilesPreviewView renders directory sort/listing, open-files two-line rows, sandbox iframe, and XSS-safe filenames', async () => {
  const doc = createFakeDocument();
  const xssFilename = '<img src=x onerror=alert(1)>.md';
  const calls = [];
  const uploads = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      calls.push({ path, method: init?.method ?? 'GET', body: init?.body });
      if (path.startsWith('/api/files?')) {
        const params = new URLSearchParams(path.split('?')[1]);
        const sort = params.get('sort');
        const items = sort === 'size'
          ? [{ name: 'big.txt', dir: false, size: 900 }, { name: xssFilename, dir: false, size: 12 }]
          : [{ name: 'sub', dir: true, size: 0 }, { name: xssFilename, dir: false, size: 12 }];
        return jsonResponse({ items });
      }
      if (path === '/api/preview/open' && init?.method === 'POST') {
        const body = JSON.parse(init.body);
        if (body.action === 'open') {
          return jsonResponse({
            rev: 2,
            active_rev: 2,
            last_active_id: 'doc-1',
            ver: 'v-10',
            meta: 'm-10',
            items: [{ id: 'doc-1', rel: `docs/${xssFilename}`, name: xssFilename, rev: 1 }],
          });
        }
        return jsonResponse({ rev: 3, active_rev: 3, last_active_id: null, items: [] });
      }
      if (path.startsWith('/api/upload?')) {
        uploads.push(path);
        return jsonResponse({ ok: true });
      }
      if (path === '/api/read' && JSON.parse(init.body).open) {
        // Legacy multiplexed reading protocol: `{open:{rel,name,no_ptr}}` returns the shared position.
        return jsonResponse({ pos: { v: 1, view: 'pdf', tp: { on: false, mode: 'zh' }, at: { page: 3, rel: 0.2 } },
          t: 5, doc: 'doc-hash', ver: 'v-10', meta: 'm-10' });
      }
      return jsonResponse({ rev: 1, last_active_id: null, items: [] });
    },
  });

  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  const existingFrame = doc.createElement('iframe');
  existingFrame.id = 'preview-frame';
  existingFrame.setAttribute('sandbox', 'allow-scripts');
  existingFrame.setAttribute('referrerpolicy', 'no-referrer');
  previewHost.appendChild(existingFrame);
  const stripHost = doc.createElement('div');
  const menuHost = doc.createElement('div');

  let view;
  const browser = createFileBrowser({ api, onStateChange: (s) => view?.renderFiles(s) });
  const openFiles = createOpenFilesController({ api, onStateChange: (s) => view?.renderOpenStrip(s) });
  const reloader = createPreviewReloadController({ onCommit: () => view?.renderPreviewContent() });
  const readingSync = createReadingSync({
    api,
    watchFactory: (url) => createFakeEventSource(url),
    onStateChange: (s) => view?.renderProgress(s),
  });

  view = mountFilesPreviewView({
    filesContainer: filesHost,
    previewContainer: previewHost,
    openStripContainer: stripHost,
    openMenuContainer: menuHost,
    browser,
    openFiles,
    reloader,
    readingSync,
    loadFileSource: async (rel) => `# Heading for ${rel}`,
    markdownDom: {
      toNodes(src) {
        const p = doc.createElement('p');
        p.textContent = `rendered:${src.length}`;
        return p;
      },
    },
    document: doc,
  });
  const renderedText = () => findAll(view.elements.renderedPane, (n) => n.tagName === 'P').map((n) => n.textContent).join('');

  // Adopted single pre-existing sandbox iframe: allow-scripts ONLY, NEVER allow-same-origin
  assert.equal(view.elements.previewFrame, existingFrame);
  assert.equal(findAll(previewHost, (n) => n.tagName === 'IFRAME').length, 1);
  assert.equal(view.elements.previewFrame.getAttribute('sandbox'), 'allow-scripts');
  assert.equal(view.elements.previewFrame.getAttribute('referrerpolicy'), 'no-referrer');
  assert.doesNotMatch(view.elements.previewFrame.getAttribute('sandbox'), /allow-same-origin/i);

  // Load directory and verify XSS filename rendered strictly via textContent (0 innerHTML writes)
  await browser.loadDir('docs', { sort: 'name' });
  const rows = findAll(view.elements.filesList, (n) => n.getAttribute('data-rel') !== null);
  assert.equal(rows.length, 3);
  assert.equal(rows[0].parentNode.classList.contains('up'), true);
  assert.equal(rows[0].getAttribute('data-rel'), '');
  const xssRow = rows.find((r) => r.getAttribute('data-rel') === `docs/${xssFilename}`);
  assert.ok(xssRow);
  const xssNameEl = findAll(xssRow, (n) => n.classList.contains('ws-file-name'))[0];
  assert.equal(xssNameEl.textContent, xssFilename);
  assert.equal(xssNameEl.getAttribute('title'), xssFilename);
  assert.equal(xssNameEl.innerHTMLWrites, 0);

  // Sort control is a 1-tap cycling <button> (name -> mtime -> size -> name), not a native <select>.
  assert.equal(view.elements.sortSelect.tagName, 'BUTTON');
  assert.equal(view.elements.sortSelect.getAttribute('data-sort'), 'name');
  view.elements.sortSelect.click();
  await tick();
  assert.equal(view.elements.sortSelect.getAttribute('data-sort'), 'mtime');
  view.elements.sortSelect.click();
  await tick();
  await tick();
  assert.equal(view.elements.sortSelect.getAttribute('data-sort'), 'size');
  const sortedRows = findAll(view.elements.filesList, (n) => n.getAttribute('data-rel') !== null);
  assert.equal(sortedRows[1].getAttribute('data-rel'), 'docs/big.txt');

  // Click XSS .md file row -> opens via openFiles + reloads preview + defaults to rendered mode
  const targetRow = sortedRows.find((r) => r.getAttribute('data-rel') === `docs/${xssFilename}`);
  targetRow.click();
  await tick();
  await tick();
  assert.equal(view.elements.previewTitle.textContent, xssFilename);
  assert.equal(view.elements.previewTitle.innerHTMLWrites, 0);
  assert.equal(view.previewMode, 'rendered');
  assert.equal(view.elements.renderedPane.hidden, false);
  assert.match(renderedText(), /^rendered:\d+$/);
  assert.equal(view.elements.renderedPane.innerHTMLWrites, 0);
  // Reading sync knows the committed document and its CAS base; without an attached geometry surface
  // the restore stays deferred (legacy: hidden pane), so the save gate remains closed.
  assert.equal(readingSync.state.docKey, `docs/${xssFilename}`);
  assert.equal(readingSync.state.baseRev, 5);
  assert.equal(readingSync.state.restored, false);
  view.elements.filesList.scrollTop = 73;
  await browser.refreshDir();
  assert.equal(view.elements.filesList.scrollTop, 73);
  assert.equal(findAll(view.elements.filesList, (n) => n.classList.contains('sel'))[0].firstChild.getAttribute('data-rel'), `docs/${xssFilename}`);

  // Switching to source mode shows raw textContent safely
  view.setPreviewMode('source');
  assert.equal(view.elements.sourcePre.hidden, false);
  assert.equal(view.elements.sourcePre.textContent, `# Heading for docs/${xssFilename}`);

  // Mark open file stale independently of active and verify both classes appear together on two-line row
  openFiles.setLoadedMetadata('doc-1', { ver: 'v-old' });
  await openFiles.checkUpdates(async () => ({ states: { 'doc-1': { status: 'ok', ver: 'v-new' } } }));
  const openRows = findAll(stripHost, (n) => n.getAttribute('data-file-id') === 'doc-1');
  assert.equal(openRows.length, 1);
  assert.equal(openRows[0].classList.contains('active'), true);
  assert.equal(openRows[0].classList.contains('stale'), true);
  assert.equal(openRows[0].classList.contains('is-active'), true);
  assert.equal(openRows[0].classList.contains('is-alert'), true);
  const openName = findAll(openRows[0], (n) => n.classList.contains('ws-open-name'))[0];
  const openSub = findAll(openRows[0], (n) => n.classList.contains('ws-menu-sub'))[0];
  assert.equal(openName.textContent, xssFilename);
  assert.equal(openSub.textContent, 'docs');

  // Switch back to rendered and frame modes
  view.setPreviewMode('rendered');
  assert.equal(view.elements.renderedPane.hidden, false);
  assert.equal(view.elements.sourcePre.hidden, true);
  assert.match(renderedText(), /^rendered:\d+$/);

  // Frame mode belongs to isolated documents only; a Markdown file keeps the frame hidden.
  assert.equal(view.setPreviewMode('frame'), false);
  assert.equal(view.elements.previewFrame.hidden, true);
  assert.equal(view.elements.previewFrame.getAttribute('sandbox'), 'allow-scripts');

  // Reading progress indicator updates cleanly and never labels an alert badge '已同步'
  assert.equal(view.elements.progressBadge.textContent, '第 3 页');
  assert.equal(view.elements.progressBadge.hidden, true);
  view.renderProgress({ docKey: 'notes/readme.md', loading: false, watchStatus: 'open', error: 'network failed', serverPosition: null });
  assert.equal(view.elements.progressBadge.hidden, false);
  assert.equal(view.elements.progressBadge.classList.contains('is-alert'), true);
  assert.equal(view.elements.progressBadge.textContent, '同步异常');
  assert.equal(view.elements.progressBadge.getAttribute('title'), '同步异常：network failed');
  view.renderProgress({ docKey: 'notes/readme.md', loading: false, watchStatus: 'reconnecting', error: null, watchError: null, serverPosition: null });
  assert.equal(view.elements.progressBadge.hidden, false);
  assert.equal(view.elements.progressBadge.classList.contains('is-alert'), false);
  assert.equal(view.elements.progressBadge.textContent, '重连中…');
  view.renderProgress({ docKey: 'notes/readme.md', loading: false, watchStatus: 'open', error: null, watchError: null, serverPosition: null });
  assert.equal(view.elements.progressBadge.hidden, true);
  assert.equal(view.elements.progressBadge.textContent, '已同步');

  readingSync.close();
  view.dispose();
  assert.equal(view.disposed, true);
  assert.equal(filesHost.children.length, 0);
  // Adopted #preview-frame is restored cleanly back to previewHost on dispose
  assert.equal(previewHost.children.length, 1);
  assert.equal(previewHost.children[0], existingFrame);
});

test('a directory refresh never replaces or supersedes foreground navigation', async () => {
  const pending = [];
  const browser = createFileBrowser({ api: { getJson(path, { signal }) {
    const result = Promise.withResolvers();
    pending.push({ path, signal, ...result });
    return result.promise;
  } } });
  const ok = (name) => ({ ok: true, data: { items: [{ name }] } });
  const first = browser.loadDir('a');
  pending[0].resolve(ok('old'));
  await first;
  const refresh = browser.refreshDir();
  assert.equal(browser.state.loading, false);
  assert.equal(browser.refreshDir(), refresh);
  const navigation = browser.loadDir('b');
  assert.equal(pending[1].signal.aborted, true);
  assert.equal(browser.refreshDir(), refresh);
  pending[2].resolve(ok('foreground'));
  await navigation;
  pending[1].resolve(ok('stale'));
  assert.equal((await refresh).reason, 'superseded');
  assert.equal(browser.state.relPath, 'b');
  assert.equal(browser.state.items[0].name, 'foreground');
  assert.equal(pending.length, 3);
});

test('mountTranslateView translates the bound document into one immersive stream and caches by content key', async () => {
  const doc = createSharedFakeDocument();
  const posts = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = JSON.parse(init.body);
      posts.push({ path, body });
      if (path === '/api/translate') return jsonResponse({ results: body.texts.map(() => ({ ok: true, text: '这是一段完整的中文译文。' })) });
      return jsonResponse(body.get ? { hits: {} } : { ok: true });
    },
  });
  const container = doc.createElement('div');
  const longEnglish = 'This is a sufficiently long English paragraph that clearly exceeds the letter threshold for translation.';
  const view = mountTranslateView({ container, api, document: doc, window: null, setTimer: () => 0, clearTimer: () => {} });
  view.setDocument({ kind: 'text', rel: 'notes/paper.txt', name: 'paper.txt', text: longEnglish });
  assert.equal(posts.length, 0);
  assert.equal(view.activate(), true);
  for (let i = 0; i < 10; i++) await tick();
  const translate = posts.filter((p) => p.path === '/api/translate').map((p) => p.body);
  assert.deepEqual(translate, [{ texts: [longEnglish], target: 'zh-Hans' }]);
  const puts = posts.filter((p) => p.body.put).map((p) => p.body.put[0]);
  assert.equal(puts.length, 1);
  assert.match(puts[0].k, /^tp:6:zh-Hans:im-model:[0-9a-z]+$/);
  assert.equal(puts[0].src, 'notes/paper.txt');
  const unit = findAll(container, (n) => n.classList?.contains('tp-unit'))[0];
  assert.deepEqual(unit.children.map((c) => c.className), ['tp-src', 'tp-zh']);
  assert.equal(unit.children[1].textContent, '这是一段完整的中文译文。');

  view.dispose();
  assert.equal(view.disposed, true);
  assert.equal(container.children.length, 0);
});

test('preview translation toolbar keeps painted units, separates zoom, and preserves source mode on reload', async () => {
  const doc = createSharedFakeDocument();
  const posts = [];
  const values = new Map([['sort', 'name']]);
  const storage = { getItem: (key) => values.get(key), setItem: (key, value) => values.set(key, value) };
  const api = createApiClient({ fetchImpl: async (path, init) => {
    if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
    const body = JSON.parse(init.body);
    posts.push({ path, body });
    if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: 'f', item: { id: 'f' },
      items: [{ id: 'f', name: 'paper.txt', rel: 'paper.txt', rev: 1 }] });
    if (path === '/api/translate') return jsonResponse({ results: body.texts.map(() => ({ ok: true, text: '这是完整的译文。' })) });
    return jsonResponse(body.get ? { hits: {} } : { ok: true, states: {} });
  } });
  const browser = createFileBrowser({ api, storage });
  assert.equal(browser.state.sort, 'mtime');
  await browser.loadDir('', { sort: 'size' });
  assert.equal(createFileBrowser({ api, storage }).state.sort, 'size');
  const preview = mountFilesPreviewView({ document: doc, filesContainer: doc.createElement('div'),
    previewContainer: doc.createElement('div'), browser, openFiles: createOpenFilesController({ api }),
    reloader: createPreviewReloadController(), storage,
    loadFileSource: async () => 'This English test paragraph contains enough words to be translated into Chinese.',
  });
  const { translateHost, translateBtn, zoomInBtn } = preview.elements;
  const translation = mountTranslateView({ container: translateHost, api, document: doc, window: null, storage });
  preview.setTranslateController(translation);
  await preview.openAndReloadDocument('paper.txt');
  assert.equal(translateHost.hidden, true);
  assert.equal(translateBtn.hidden, false);
  const findKey = () => doc.dispatch('keydown', { ctrlKey: true, key: 'f' });
  assert.equal(findKey().defaultPrevented, false);
  translateBtn.click();
  await tick();
  assert.equal(translation.mode, 'zh');
  assert.equal(translateHost.hidden, false);
  assert.equal(findKey().defaultPrevented, true);
  const unit = translation.units[0].el;
  const font = translation.fontSize;
  zoomInBtn.click();
  assert.equal(translation.fontSize, font + 1);
  assert.equal(translation.flow.style.getPropertyValue('--tp-base'), `${font + 1}px`);
  assert.equal(preview.textZoom, 1);
  translateBtn.click();
  assert.equal(translation.mode, 'src');
  assert.equal(findKey().defaultPrevented, false);
  zoomInBtn.click();
  assert.ok(preview.textZoom > 1);
  translateBtn.click();
  await tick();
  assert.equal(translation.mode, 'zh');
  assert.equal(translation.units[0].el, unit);
  assert.equal(posts.filter(({ path }) => path === '/api/translate').length, 1);
  translateBtn.click();
  assert.equal((await preview.reloadPreview()).status, 'committed');
  assert.equal(translation.on, true);
  assert.equal(translation.mode, 'src');
  assert.equal(translateHost.hidden, true);
  assert.equal(posts.some(({ body }) => body.purge), false);
  preview.dispose();
  translation.dispose();
  assert.equal(findKey().defaultPrevented, false);
});

test('mountFilesPreviewView per-device previewMode controls wide/narrow translation layout without auto-translating fresh docs', async () => {
  const doc = createSharedFakeDocument();
  const storage = { map: new Map(), getItem(k) { return this.map.get(k) ?? null; }, setItem(k, v) { this.map.set(k, v); } };
  const api = createApiClient({ fetchImpl: async (path, init) => {
    if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
    const body = JSON.parse(init.body);
    if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: 'p1', item: { id: 'p1' },
      items: [{ id: 'p1', name: 'slides.pdf', rel: 'slides.pdf', rev: 1 }] });
    return jsonResponse(body.get ? { hits: {} } : { ok: true, states: {} });
  } });
  const browser = createFileBrowser({ api, storage });
  let mode = 'zh';
  let on = false;
  let allowBoth = false;
  const listeners = new Set();
  const modeCalls = [];
  const fakeTranslate = {
    get on() { return on; },
    get active() { return on; },
    get mode() { return mode; },
    flow: doc.createElement('div'),
    fontSize: 16,
    canTranslate: () => true,
    allowBoth(v) { allowBoth = Boolean(v); },
    setDocument() { on = false; mode = 'zh'; },
    subscribeState(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    setMode(next) {
      modeCalls.push(next);
      on = true;
      mode = next === 'both' && !allowBoth ? 'zh' : next;
      for (const fn of listeners) fn({ on, active: on, mode });
    },
    toggle() {
      if (!on) this.setMode('zh');
      else this.setMode(mode === 'zh' ? 'src' : 'zh');
    },
    async applyState(st) {
      on = Boolean(st?.on);
      mode = st?.mode || 'zh';
      for (const fn of listeners) fn({ on, active: on, mode });
      return { back: true };
    },
    progress: () => ({ done: 0, total: 0 }),
    pdfPosition: () => ({ page: 2, rel: 0.3 }),
    placePage: () => true,
    syncPdfParagraphs: () => false,
    relayout: () => {},
  };
  const fakePdfDoc = { numPages: 2, getPage: async () => ({ getViewport: () => ({ width: 600, height: 800 }), getTextContent: async () => ({ items: [] }) }) };
  const pdfLibrary = { getDocument: () => ({ promise: Promise.resolve(fakePdfDoc) }) };
  const preview = mountFilesPreviewView({
    document: doc,
    filesContainer: doc.createElement('div'),
    previewContainer: doc.createElement('div'),
    browser,
    openFiles: createOpenFilesController({ api }),
    reloader: createPreviewReloadController(),
    pdfLibrary,
    vectorPages: false,
    storage,
    previewMode: 'zh',
    loadFileSource: async () => ({
      kind: 'pdf',
      doc: fakePdfDoc,
      geometry: [{ width: 600, height: 800 }, { width: 600, height: 800 }],
      rel: 'slides.pdf',
      name: 'slides.pdf',
    }),
  });
  preview.elements.previewRoot.clientWidth = 900; // wide enough for both (>= 720)
  preview.setTranslateController(fakeTranslate);
  await preview.openAndReloadDocument('slides.pdf');
  assert.equal(preview.activeDocument?.kind, 'pdf');

  // Fresh untranslated PDF stays untranslated even when previewMode is 'zh' or switched to 'both'.
  assert.equal(fakeTranslate.on, false);
  preview.setPreviewTranslateMode('both');
  assert.equal(fakeTranslate.on, false);
  preview.setPreviewTranslateMode('zh');
  assert.equal(fakeTranslate.on, false);

  // Clicking translate while previewMode='zh' on a 900px PDF stays in 'zh' (does NOT auto-upgrade to 'both').
  preview.elements.translateBtn.click();
  assert.equal(fakeTranslate.on, true);
  assert.equal(fakeTranslate.mode, 'zh');

  // Live switching previewMode in Layout Studio updates the active translated doc immediately.
  preview.setPreviewTranslateMode('both');
  assert.equal(fakeTranslate.mode, 'both');
  preview.setPreviewTranslateMode('src');
  assert.equal(fakeTranslate.mode, 'src');
  preview.setPreviewTranslateMode('zh');
  assert.equal(fakeTranslate.mode, 'zh');

  // Manual top-bar override to 'both' works even when previewMode='zh', and degrades to 'zh' when narrowed.
  const bothBtn = preview.elements.translateLayout.querySelector('[data-v="both"]');
  bothBtn.click();
  assert.equal(fakeTranslate.mode, 'both');
  preview.elements.previewRoot.clientWidth = 500;
  preview.setPreviewTranslateMode('both');
  assert.equal(fakeTranslate.mode, 'zh');

  // When previewMode='src' on a fresh untranslated doc, clicking translate still opens 'zh' (never snaps back to 'src').
  on = false;
  mode = 'zh';
  preview.elements.previewRoot.clientWidth = 900;
  preview.setPreviewTranslateMode('src');
  preview.elements.translateBtn.click();
  assert.equal(fakeTranslate.on, true);
  assert.equal(fakeTranslate.mode, 'zh');

  preview.dispose();
});

test('mountExplainerView preserves unsaved draft across watch_sync resync, handles start/cancel/retry, and legacy attempt switch', async () => {
  const doc = createSharedFakeDocument();
  const sources = [];
  const requests = [];
  const answer = { id: 't1:assistant', role: 'assistant', text: 'v2 answer', turn_id: 't1', attempts_count: 2, active_version: 2 };
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      requests.push({ path, method: init?.method ?? 'GET', body });
      const job = (status, at) => ({ job_id: 'job-1', eid: 'main', kind: 'ask', status, stage: status, updated_at: at, cancellable: status === 'running' });
      if (path === '/api/explain/ask') return jsonResponse({ ok: true, job: job('running', 1) });
      if (path === '/api/explain/job/cancel') return jsonResponse({ ok: true, job: job('canceled', 2) });
      if (path === '/api/explain/turn/retry') return jsonResponse({ ok: true, job: { ...job('completed', 3), job_id: 'job-2' } });
      if (path === '/api/explain/turn/attempt') return jsonResponse({ ok: true });
      if (path.startsWith('/api/explain/session')) return jsonResponse({ events: [answer], total: 1, offset: 0 });
      if (path.startsWith('/api/explain/job')) return jsonResponse({ jobs: [] });
      return jsonResponse({});
    },
  });

  let view;
  const controller = createExplainerController({
    api,
    watchFactory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
    onStateChange: (state) => view?.render(state),
  });
  const scroller = createExplainScroller({
    measureViewport: () => ({
      scrollTop: view?.elements?.stream?.scrollTop ?? 0,
      clientHeight: view?.elements?.stream?.clientHeight ?? 400,
      scrollHeight: view?.elements?.stream?.scrollHeight ?? 600,
    }),
    setScrollTop: (top) => {
      if (view?.elements?.stream) view.elements.stream.scrollTop = top;
    },
  });

  const container = doc.createElement('div');
  doc.body.appendChild(container);
  view = mountExplainerView({ container, controller, scroller, document: doc, window: null });
  await controller.refresh();
  sources[0].emit('open');

  // Type draft into textarea -> synced to controller
  view.elements.promptInput.value = 'Unsaved question on Theorem 7';
  view.elements.promptInput.dispatch('input');
  assert.equal(controller.state.draft, 'Unsaved question on Theorem 7');

  // Server triggers watch_sync refresh -> textarea draft MUST survive untouched!
  sources[0].emit('message', { data: JSON.stringify({ type: 'explain_stream_refresh', reason: 'watch_sync' }) });
  await tick();
  await tick();
  assert.equal(controller.state.draft, 'Unsaved question on Theorem 7');
  assert.equal(view.elements.promptInput.value, 'Unsaved question on Theorem 7');

  // Start via the send button -> POST /api/explain/ask clears the submitted prompt; the job chip can cancel it.
  view.elements.startBtn.click();
  await tick();
  await tick();
  assert.equal(requests.find((r) => r.path === '/api/explain/ask').body.question, 'Unsaved question on Theorem 7');
  assert.equal(controller.state.activeJob.status, 'running');
  assert.equal(view.elements.promptInput.value, '');
  assert.equal(view.elements.startBtn.disabled, true);
  container.querySelector('[data-action="job-cancel"]').click();
  await tick();
  await tick();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/job/cancel').body, { job_id: 'job-1' });
  assert.equal(controller.state.activeJob, null);
  // Canceling returns the submitted question to the empty composer (legacy draft recovery).
  assert.equal(view.elements.promptInput.value, 'Unsaved question on Theorem 7');

  // [data-turn-id] selects the assistant turn section, never its buttons.
  const turnCards = findAll(view.elements.stream, (n) => n.getAttribute?.('data-turn-id') === 't1');
  assert.equal(turnCards.length, 1);
  assert.equal(turnCards[0].tagName, 'SECTION');
  turnCards[0].querySelector('[data-action="retry-turn"]').click();
  await tick();
  await tick();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/turn/retry').body, { eid: 'main', turn_id: 't1', mode: 'same_params', background: true });

  // Version navigation posts the legacy {eid, turn_id, version} switch and reloads the stream.
  container.querySelector('[data-action="attempt-prev"]').click();
  await tick();
  await tick();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/turn/attempt').body, { eid: 'main', turn_id: 't1', version: 1 });
  assert.equal(controller.state.draft, 'Unsaved question on Theorem 7');

  controller.close();
  view.dispose();
  assert.equal(view.disposed, true);
  assert.equal(container.children.length, 0);
});

test('createWorkspaceShell mounts core views and dynamically mounts ONLY enabled optional views, disposing all cleanly', async () => {
  const doc = createSharedFakeDocument();
  const ids = [
    ['workspace-root', 'div'],
    ['winstrip-trigger', 'button'],
    ['winstrip-menu', 'div', { hidden: true }],
    ['pvstrip-trigger', 'button'],
    ['pvstrip', 'nav'],
    ['pvstrip-menu', 'div', { hidden: true }],
    ['ws-status', 'span'],
    ['term-reclaim', 'button', { hidden: true }],
    ['term-read-mode', 'button'],
    ['sys-shell-toggle', 'button'],
    ['sys-shell-drawer', 'section', { hidden: true }],
    ['sys-shell-close', 'button'],
    ['terminal-main-viewport', 'div'],
    ['terminal-sys-viewport', 'div'],
    ['files-pane', 'aside'],
    ['preview-pane', 'section'],
    ['preview-frame', 'iframe', { contentWindow: { tag: 'frame' } }],
    ['optional-panels', 'aside', { hidden: true }],
    ['translate-panel', 'section', { hidden: true }],
    ['explainer-panel', 'section', { hidden: true }],
    ['control-panel-pane', 'section', { hidden: true }],
    ['voice-panel', 'section', { hidden: true }],
    ['toggle-translate', 'button', { hidden: true }],
    ['toggle-explainer', 'button', { hidden: true }],
    ['toggle-control-panel', 'button', { hidden: true }],
    ['toggle-voice', 'button', { hidden: true }],
  ];
  for (const [id, tag, extra] of ids) doc.register(id, tag, extra);

  const win = {
    location: { protocol: 'http:', host: '127.0.0.1:8855', origin: 'http://127.0.0.1:8855' },
    addEventListener() {},
    removeEventListener() {},
  };
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      return jsonResponse({});
    },
  });

  // Case 1: disabled optional capabilities -> ZERO optional view imports or mounts
  const viewImportsDisabled = [];
  const shellDisabled = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    viewLoader: async (name) => { viewImportsDisabled.push(name); return {}; },
    socketFactory: (url) => ({ url, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  assert.deepEqual(viewImportsDisabled, []);
  assert.equal(shellDisabled.mountedViews.has('terminal-main'), true);
  assert.equal(shellDisabled.mountedViews.has('files-preview'), true);
  assert.equal(shellDisabled.mountedViews.has('explainer'), false);
  assert.equal(shellDisabled.mountedViews.has('voice'), false);
  shellDisabled.dispose();
  assert.equal(doc.getElementById('terminal-main-viewport').children.length, 0);

  // Case 2: enabled translate + control-panel with default shared/render.js resolution -> dynamically loads and mounts only those views
  const shellEnabled = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['translate', 'control-panel'] },
    renderers: {},
    socketFactory: (url) => ({ url, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  assert.equal(shellEnabled.mountedViews.has('translate'), true);
  assert.equal(shellEnabled.mountedViews.has('control-panel'), true);
  assert.equal(shellEnabled.mountedViews.has('explainer'), false);
  assert.equal(doc.getElementById('toggle-translate').hidden, false);
  assert.equal(doc.getElementById('toggle-explainer').hidden, true);

  shellEnabled.dispose();
  assert.equal(shellEnabled.mountedViews.size, 0);
  assert.equal(doc.getElementById('control-panel-pane').children.length, 0);
  assert.equal(doc.getElementById('translate-panel').children.length, 0);
});

test('renderSanitizedMarkdown strips iframe srcdoc, entity-obfuscated javascript:, and forms while preserving benign prose', () => {
  const doc = createFakeDocument();
  const target = doc.createElement('div');
  const rawHtml = [
    '<p>Read javascript: The Good Parts with only=true enabled.</p>',
    '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
    '<a href="&#106;avascript:alert(2)">bad link</a>',
    '<form action="https://evil.example"><input name="x"></form>',
    '<a href="https://example.org/docs">good link</a>',
  ].join('');
  const renderer = { renderMarkdown: () => rawHtml };
  const ok = renderSanitizedMarkdown(target, 'input', renderer);
  assert.equal(ok, true);
  assert.match(target.innerHTML, /Read javascript: The Good Parts with only=true enabled\./);
  assert.match(target.innerHTML, /https:\/\/example\.org\/docs/);
  assert.doesNotMatch(target.innerHTML, /<iframe/i);
  assert.doesNotMatch(target.innerHTML, /srcdoc/i);
  assert.doesNotMatch(target.innerHTML, /<script/i);
  assert.doesNotMatch(target.innerHTML, /<form/i);
  assert.doesNotMatch(target.innerHTML, /href\s*=\s*["'][^"']*javascript:/i);
  assert.doesNotMatch(target.innerHTML, /&#106;/i);
});

test('repeated re-renders in files-preview, translate, and explainer views do NOT leak per-render listeners', () => {
  const doc = createFakeDocument();
  const api = createApiClient({ fetchImpl: async () => jsonResponse({ items: [], jobs: [], turns: [] }) });

  // 1. files-preview-view: repeated renderFiles and renderOpenStrip clear previous row listeners
  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  const stripHost = doc.createElement('div');
  const browser = createFileBrowser({ api });
  const openFiles = createOpenFilesController({ api });
  const reloader = createPreviewReloadController();
  const fpView = mountFilesPreviewView({
    filesContainer: filesHost,
    previewContainer: previewHost,
    openStripContainer: stripHost,
    browser,
    openFiles,
    reloader,
    document: doc,
  });
  fpView.renderFiles({ relPath: 'a/b', sort: 'name', items: [{ name: 'f1.txt', dir: false, size: 10 }] });
  const oldRowBtn = findAll(fpView.elements.filesList, (n) => n.getAttribute('data-rel') === 'a/b/f1.txt')[0];
  const oldCrumbBtn = findAll(fpView.elements.breadcrumbNav, (n) => n.getAttribute('data-crumb') === 'a')[0];
  assert.equal(oldRowBtn.listenerCount('click'), 1);
  assert.equal(oldCrumbBtn.listenerCount('click'), 1);
  fpView.renderFiles({ relPath: 'a/b', sort: 'name', items: [{ name: 'f2.txt', dir: false, size: 20 }] });
  assert.equal(oldRowBtn.listenerCount('click'), 0);
  assert.equal(oldCrumbBtn.listenerCount('click'), 0);

  openFiles.applyWatchSnapshot({
    rev: 1,
    active_rev: 1,
    last_active_id: 'o1',
    items: [{ id: 'o1', rel: 'a/f1.txt', name: 'f1.txt', rev: 1 }],
  });
  fpView.renderOpenStrip();
  const oldSelectBtn = findAll(stripHost, (n) => n.getAttribute('data-action') === 'select-open-file')[0];
  assert.equal(oldSelectBtn.listenerCount('click'), 1);
  fpView.renderOpenStrip();
  assert.equal(oldSelectBtn.listenerCount('click'), 0);
  fpView.dispose();

  // 2. translate-view: repeated activation binds the stream scroll listener once; dispose removes it
  const trDoc = createSharedFakeDocument();
  const trHost = trDoc.createElement('div');
  const trView = mountTranslateView({ container: trHost, document: trDoc, window: null });
  trView.setDocument({ kind: 'text', rel: 'a.txt', name: 'a.txt', text: 'An English paragraph that is long enough to be translated here.' });
  trView.activate();
  const trFlow = findAll(trHost, (n) => n.classList?.contains('tp-flow'))[0];
  assert.equal(trFlow.listenerCount('scroll'), 1);
  trView.activate();
  assert.equal(trFlow.listenerCount('scroll'), 1);
  trView.dispose();
  assert.equal(trFlow.listenerCount('scroll'), 0);

  // 3. explainer-view: keyed re-renders reuse unchanged turns and detach replaced ones (no listener growth)
  const exDoc = createSharedFakeDocument();
  const exHost = exDoc.createElement('div');
  exDoc.body.appendChild(exHost);
  const exCtrl = createExplainerController({ api, connectOnInit: false });
  const exView = mountExplainerView({ container: exHost, controller: exCtrl, document: exDoc, window: null });
  const turnState = (text) => ({
    ...exCtrl.state,
    events: [{ id: 'a1', role: 'assistant', text, turn_id: 't1', attempts_count: 2, active_version: 1 }],
    change: { kind: 'stream' },
  });
  const attemptButtons = () => findAll(exView.elements.stream, (n) => n.getAttribute?.('data-action') === 'attempt-next');
  exView.render(turnState('ok'));
  const oldAttemptBtn = attemptButtons()[0];
  assert.equal(oldAttemptBtn.listenerCount('click'), 1);
  exView.render(turnState('ok'));
  assert.equal(attemptButtons()[0], oldAttemptBtn);
  assert.equal(oldAttemptBtn.listenerCount('click'), 1);
  exView.render(turnState('changed'));
  assert.equal(attemptButtons().length, 1);
  assert.notEqual(attemptButtons()[0], oldAttemptBtn);
  assert.equal(exView.elements.stream.contains(oldAttemptBtn), false);
  exView.dispose();
  exCtrl.close();
});

test('createWorkspaceShell handles openFiles state changes without renderStripTrigger TypeError, populates #pvstrip and wires explainer connect+refresh', async () => {
  const doc = createSharedFakeDocument();
  const ids = [
    ['workspace-root', 'div'],
    ['winstrip-trigger', 'button'],
    ['winstrip-menu', 'div', { hidden: true }],
    ['pvstrip-trigger', 'button'],
    ['pvstrip', 'nav'],
    ['pvstrip-menu', 'div', { hidden: true }],
    ['ws-status', 'span'],
    ['term-reclaim', 'button', { hidden: true }],
    ['term-read-mode', 'button'],
    ['sys-shell-toggle', 'button'],
    ['sys-shell-drawer', 'section', { hidden: true }],
    ['sys-shell-close', 'button'],
    ['terminal-main-viewport', 'div'],
    ['terminal-sys-viewport', 'div'],
    ['files-pane', 'aside'],
    ['preview-pane', 'section'],
    ['optional-panels', 'aside', { hidden: true }],
    ['translate-panel', 'section', { hidden: true }],
    ['explainer-panel', 'section', { hidden: true }],
    ['control-panel-pane', 'section', { hidden: true }],
    ['voice-panel', 'section', { hidden: true }],
    ['toggle-translate', 'button', { hidden: true }],
    ['toggle-explainer', 'button', { hidden: true }],
    ['toggle-control-panel', 'button', { hidden: true }],
    ['toggle-voice', 'button', { hidden: true }],
  ];
  for (const [id, tag, extra] of ids) doc.register(id, tag, extra);
  const frameEl = doc.register('preview-frame', 'iframe', { contentWindow: { tag: 'frame' } });
  frameEl.setAttribute('sandbox', 'allow-scripts');
  doc.getElementById('preview-pane').appendChild(frameEl);

  const apiCalls = [];
  const watches = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      apiCalls.push({ path, method: init?.method ?? 'GET', body: init?.body ? JSON.parse(init.body) : null });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [{ name: 'readme.md', dir: false, size: 42 }] });
      if (path === '/api/preview/open') {
        return jsonResponse({
          rev: 1,
          active_rev: 1,
          last_active_id: 'doc-1',
          items: [{ id: 'doc-1', rel: 'readme.md', name: 'readme.md', rev: 1 }],
        });
      }
      if (path === '/api/explain/jobs') {
        return jsonResponse({ bus_epoch: 'ep-shell', seq: 2, jobs: [], turns: [] });
      }
      return jsonResponse({});
    },
  });

  const win = {
    location: { protocol: 'http:', host: '127.0.0.1:8855', origin: 'http://127.0.0.1:8855' },
    fetch: async () => new Response('# Hello\n\nSecond paragraph', {
      status: 200,
      headers: { 'Content-Type': 'text/markdown', 'X-Doc-Meta': 'meta-1' },
    }),
    addEventListener() {},
    removeEventListener() {},
  };

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['explainer', 'translate'] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => {
      const src = createFakeEventSource(url);
      watches.push(src);
      return src;
    },
  });
  await tick();
  await tick();

  // Initial loadDir('') was triggered on startup
  assert.equal(apiCalls.some((c) => c.path.startsWith('/api/files?')), true);

  // Applying an open-files snapshot exercises renderStripTrigger cleanly and populates #pvstrip
  assert.doesNotThrow(() => {
    shell.openFiles.applyWatchSnapshot({
      rev: 2,
      active_rev: 2,
      last_active_id: 'doc-1',
      items: [{ id: 'doc-1', rel: 'readme.md', name: 'readme.md', rev: 1 }],
    });
  });
  const pvRows = findAll(doc.getElementById('pvstrip'), (n) => n.getAttribute('data-file-id') === 'doc-1');
  assert.equal(pvRows.length, 1);
  // The shared list does not choose this window's file (legacy): the trigger lights for the current one.
  shell.openFiles.setCurrent(null);
  assert.equal(doc.getElementById('pvstrip-trigger').classList.contains('is-active'), false);
  shell.openFiles.setCurrent({ id: 'doc-1', rel: 'readme.md', name: 'readme.md' });
  assert.equal(doc.getElementById('pvstrip-trigger').classList.contains('is-active'), true);

  // Opening Explainer panel connects its watch SSE and loads the legacy config, stream page and job list once
  assert.equal(watches.filter((w) => w.url.startsWith('/api/explain/watch')).length, 0);
  shell.setActiveOptionalPanel('explainer');
  await tick();
  await tick();
  assert.equal(watches.filter((w) => w.url.startsWith('/api/explain/watch')).length, 1);
  assert.equal(apiCalls.filter((c) => c.path === '/api/explain/job?eid=main').length, 1);
  assert.equal(apiCalls.filter((c) => c.path === '/api/explain/session?eid=main&limit=30').length, 1);
  assert.equal(apiCalls.filter((c) => c.path === '/api/explain/config').length, 1);

  // Read mode via #term-read-mode locks live mounted composerInput
  doc.getElementById('term-read-mode').dispatch('click');
  const mainTermView = shell.mountedViews.get('terminal-main');
  assert.equal(mainTermView.elements.composerInput.readOnly, true);
  assert.equal(mainTermView.elements.toolbar, null);

  shell.dispose();
});

test('mountTranslateView aborts in-flight work on a document switch: stale results neither paint nor cache', async () => {
  const doc = createSharedFakeDocument();
  const cachePuts = [];
  const gate = Promise.withResolvers();
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = JSON.parse(init.body);
      if (body.put) cachePuts.push(body.put[0]);
      if (path === '/api/translate') {
        await gate.promise;
        return jsonResponse({ results: body.texts.map((t) => ({ ok: true, text: t.includes('document A') ? '过期的译文' : '新的译文' })) });
      }
      return jsonResponse(body.get ? { hits: {} } : { ok: true });
    },
  });
  const container = doc.createElement('div');
  const view = mountTranslateView({ container, api, document: doc, window: null, setTimer: () => 0, clearTimer: () => {} });
  view.setDocument({ kind: 'text', rel: 'doc-a.txt', name: 'doc-a.txt', text: 'Original document A paragraph with plenty of English words.' });
  view.activate();
  for (let i = 0; i < 6; i++) await tick();
  view.setDocument({ kind: 'text', rel: 'doc-b.txt', name: 'doc-b.txt', text: 'Fresh document B paragraph with plenty of English words too.' });
  gate.resolve();
  for (let i = 0; i < 10; i++) await tick();
  assert.equal(cachePuts.some((p) => p.src === 'doc-a.txt'), false);
  const zh = findAll(container, (n) => n.classList?.contains('tp-zh'));
  assert.equal(zh.length, 1);
  assert.equal(zh[0].textContent, '新的译文');
  assert.equal(view.units[0].text, 'Fresh document B paragraph with plenty of English words too.');
  view.dispose();
});

function createFullShellDom() {
  const doc = createSharedFakeDocument();
  const ids = [
    ['workspace-root', 'div'],
    ['winstrip-trigger', 'button'],
    ['winstrip', 'nav'],
    ['winstrip-menu', 'div', { hidden: true }],
    ['pvstrip-trigger', 'button'],
    ['pvstrip', 'nav'],
    ['pvstrip-menu', 'div', { hidden: true }],
    ['ws-status', 'span'],
    ['term-reclaim', 'button', { hidden: true }],
    ['term-read-mode', 'button'],
    ['sys-shell-toggle', 'button'],
    ['sys-shell-drawer', 'section', { hidden: true }],
    ['sys-shell-close', 'button'],
    ['terminal-main-viewport', 'div'],
    ['terminal-sys-viewport', 'div'],
    ['files-pane', 'aside'],
    ['preview-pane', 'section'],
    ['optional-panels', 'aside', { hidden: true }],
    ['translate-panel', 'section', { hidden: true }],
    ['explainer-panel', 'section', { hidden: true }],
    ['control-panel-pane', 'section', { hidden: true }],
    ['voice-panel', 'section', { hidden: true }],
    ['toggle-translate', 'button', { hidden: true }],
    ['toggle-explainer', 'button', { hidden: true }],
    ['toggle-control-panel', 'button', { hidden: true }],
    ['toggle-voice', 'button', { hidden: true }],
  ];
  for (const [id, tag, extra] of ids) doc.register(id, tag, extra);
  const frameEl = doc.register('preview-frame', 'iframe', { contentWindow: { tag: 'frame' } });
  frameEl.setAttribute('sandbox', 'allow-scripts');
  doc.getElementById('preview-pane').appendChild(frameEl);
  const win = {
    location: { protocol: 'http:', host: '127.0.0.1:8855', origin: 'http://127.0.0.1:8855' },
    addEventListener() {},
    removeEventListener() {},
  };
  return { doc, win };
}

test('createWorkspaceShell populates #winstrip from /api/tmux/windows, routes select/menu POSTs, uses textContent only, and leaks zero listeners across refreshes', async () => {
  const { doc, win } = createFullShellDom();
  const calls = [];
  let activeIdx = 0;
  const xssWinName = '<img src=x onerror=alert(1)>';
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      calls.push({ path, method: init?.method ?? 'GET', body });
      if (path === '/api/tmux/windows') {
        return jsonResponse({
          ok: true,
          ws: [
            { i: 0, active: activeIdx === 0, bell: false, name: 'main' },
            { i: 2, active: activeIdx === 2, bell: true, name: xssWinName },
          ],
        });
      }
      if (path === '/api/tmux/select') {
        activeIdx = body.i;
        return jsonResponse({ ok: true });
      }
      if (path === '/api/tmux/menu') return jsonResponse({ ok: true });
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  await tick();
  await tick();

  const stripEl = doc.getElementById('winstrip');
  const firstRenderBtns = findAll(stripEl, (n) => n.tagName === 'BUTTON');
  assert.equal(firstRenderBtns.length, 3); // 2 windows + Menu action button
  const win0Btn = firstRenderBtns.find((b) => b.getAttribute('data-win-index') === '0');
  const win2Btn = firstRenderBtns.find((b) => b.getAttribute('data-win-index') === '2');
  const menuBtn = firstRenderBtns.find((b) => b.getAttribute('data-action') === 'tmux-menu');
  assert.equal(win0Btn.classList.contains('is-active'), true);
  assert.equal(win0Btn.classList.contains('is-alert'), false);
  assert.equal(win2Btn.classList.contains('is-active'), false);
  assert.equal(win2Btn.classList.contains('is-alert'), true);
  assert.equal(win2Btn.children[0].classList.contains('wt-lead'), true);
  assert.equal(win2Btn.children[0].children[0].classList.contains('wt-idx'), true);
  assert.equal(win2Btn.children[0].children[0].textContent, '2');
  assert.equal(win2Btn.children[1].classList.contains('wt-title'), true);
  assert.deepEqual(win2Btn.children[1].children.map((c) => c.textContent), ['<img src=x', 'onerror=alert(1)>']);
  assert.equal(win2Btn.innerHTMLWrites, 0);
  assert.equal(win2Btn.children[1].innerHTMLWrites, 0);
  assert.equal(win2Btn.children[1].children.every((c) => c.innerHTMLWrites === 0), true);
  assert.equal(win0Btn.listenerCount('click'), 1);
  assert.equal(win2Btn.listenerCount('click'), 1);
  assert.equal(menuBtn.listenerCount('click'), 1);

  // Clicking window 2 calls POST /api/tmux/select { i: 2 } and refreshes strip without leaking old button listeners!
  win2Btn.click();
  await tick();
  await tick();
  assert.deepEqual(
    calls.filter((c) => c.path === '/api/tmux/select').map((c) => c.body),
    [{ i: 2 }],
  );
  assert.equal(win0Btn.listenerCount('click'), 1);
  assert.equal(win2Btn.listenerCount('click'), 1);
  assert.equal(menuBtn.listenerCount('click'), 1);

  const refreshedWin2 = findAll(stripEl, (n) => n.getAttribute('data-win-index') === '2')[0];
  assert.equal(refreshedWin2, win2Btn, 'selection updates the keyed button in place');
  assert.equal(refreshedWin2.classList.contains('is-active'), true);

  // Clicking Menu action button invokes POST /api/tmux/menu
  const refreshedMenuBtn = findAll(stripEl, (n) => n.getAttribute('data-action') === 'tmux-menu')[0];
  refreshedMenuBtn.click();
  await tick();
  await tick();
  assert.equal(calls.some((c) => c.path === '/api/tmux/menu' && c.method === 'POST'), true);

  // Dispose flushes remaining per-render listeners cleanly
  const finalBtns = findAll(stripEl, (n) => n.tagName === 'BUTTON');
  shell.dispose();
  for (const btn of finalBtns) {
    assert.equal(btn.listenerCount('click'), 0);
  }
});

test('createWorkspaceShell mounts the translate view with the TP surface and sends no translation traffic until activation', async () => {
  const { doc, win } = createFullShellDom();
  const paths = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      paths.push(path);
      if (path === '/api/tmux/windows') return jsonResponse({ ok: false });
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['documents'] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  await tick();

  const trView = shell.mountedViews.get('translate');
  assert.ok(trView);
  for (const fn of ['setDocument', 'activate', 'deactivate', 'isOn', 'getState', 'applyState', 'dispose', 'captureAnchor', 'restoreAnchor']) {
    assert.equal(typeof trView[fn], 'function', fn);
  }
  assert.equal(trView.isOn(), false);
  assert.equal(trView.mode, 'zh');
  const preview = shell.mountedViews.get('files-preview');
  assert.equal(preview.translateController, trView);
  assert.equal(preview.elements.translateHost.parentNode, preview.elements.previewBody);
  assert.equal(preview.elements.translateHost.id, 'tp-host');
  assert.equal(preview.elements.translateHost.hidden, true);
  assert.equal(paths.some((p) => p === '/api/translate' || p === '/api/tr/cache'), false);

  shell.dispose();
});



test('createWorkspaceShell mounts the legacy control panel lazily: zero requests before activation, legacy routes after, stops on close', async () => {
  const { createFakeDocument: createRichDocument, createFakeWindow } = await import('./helpers/fake-dom.mjs');
  const doc = createRichDocument();
  for (const id of ['optional-panels', 'control-panel-pane', 'toggle-control-panel']) {
    doc.register(id, id.startsWith('toggle') ? 'button' : 'section');
  }
  const win = createFakeWindow({ document: doc });
  const paths = [];
  const api = createApiClient({
    fetchImpl: async (path) => {
      paths.push(String(path));
      return jsonResponse({});
    },
  });
  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['control-panel'] },
    renderers: { mountXtermTerminal: null, documentRenderer: null },
    socketFactory: () => ({ close() {} }),
    watchFactory: () => ({ addEventListener() {}, removeEventListener() {}, close() {} }),
  });
  const before = paths.filter((p) => !p.startsWith('/api/preview') && !p.startsWith('/api/read'));
  assert.deepEqual(before.filter((p) => /\/api\/(ucp|hosts|vpnbox|colab|claude|cpa|searxng|code|svc)/.test(p)), [],
    'disabled-until-opened: no control-panel traffic before activation');
  assert.equal(paths.some((p) => p.includes('/api/admin/policy')), false, 'the deleted stub route is never called');
  const toggle = doc.getElementById('toggle-control-panel');
  assert.equal(toggle.hidden, false);
  toggle.dispatch('click');
  await tick();
  await tick();
  assert.equal(doc.getElementById('control-panel-pane').hidden, false);
  // The default tab is an embedded service UI (lazily created iframe); the models tab hydrates from legacy routes.
  const pane = doc.getElementById('control-panel-pane');
  const modelsTab = pane.querySelectorAll('[role="tab"]').find((b) => b.dataset.v === 'models');
  assert.ok(modelsTab, 'models tab present');
  modelsTab.click();
  await tick();
  await tick();
  assert.equal(paths.some((p) => p.startsWith('/api/ucp/routes')), true, 'models tab hydrates from /api/ucp/routes');
  toggle.dispatch('click');
  assert.equal(doc.getElementById('control-panel-pane').hidden, true);
  shell.dispose();
});

test('preview file trigger stays quiet when empty (no verbose Chinese placeholder) and clicking an unloaded active open-file restores content', async () => {
  const { readFile } = await import('node:fs/promises');
  const html = await readFile(new URL('../index.html', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /class="[^"]*\bws-topbar\b/, 'no extra global topbar in index.html');
  assert.doesNotMatch(html, /<h2[^>]*>\s*终端\s*<\/h2>/, 'no banned 终端 pane title');

  const doc = createFakeDocument();
  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  const menuHost = doc.createElement('div');
  const loadedRels = [];
  const api = createApiClient({
    fetchImpl: async (path, init = {}) => {
      if (path === '/api/preview/open' && init.method === 'POST') {
        const body = JSON.parse(init.body);
        return jsonResponse({ item: { id: 'o1', rel: body.rel, name: body.name || 'notes.md', rev: 2 }, rev: 2, active_rev: 2 });
      }
      return jsonResponse({ items: [] });
    },
  });
  const browser = createFileBrowser({ api });
  const openFiles = createOpenFilesController({ api });
  const reloader = createPreviewReloadController();
  const view = mountFilesPreviewView({
    filesContainer: filesHost,
    previewContainer: previewHost,
    openMenuContainer: menuHost,
    browser,
    openFiles,
    reloader,
    document: doc,
    loadFileSource: async (rel) => {
      loadedRels.push(rel);
      return { kind: 'text', rel, name: 'notes.md', text: 'Restored preview body' };
    },
  });

  // 0 files open -> quiet empty gray pill with ZERO "打开的文件" / "请选择文件" text
  const trigger = view.elements.fileTriggerBtn;
  assert.equal(trigger.classList.contains('pv-empty'), true);
  assert.equal(view.elements.previewTitle.textContent, '');
  assert.doesNotMatch(trigger.textContent, /打开的文件|请选择文件/);

  // Server snapshot marks o1 active while currentDoc is still unloaded -> clicking menu row MUST open & render it
  openFiles.applyWatchSnapshot({
    rev: 1,
    active_rev: 1,
    last_active_id: 'o1',
    items: [{ id: 'o1', rel: 'notes.md', name: 'notes.md', rev: 1 }],
  });
  view.renderOpenStrip();
  const rowBtn = findAll(menuHost, (n) => n.getAttribute('data-action') === 'select-open-file')[0];
  assert.ok(rowBtn, 'open-file menu row rendered');
  rowBtn.dispatch('click');
  await tick();
  await tick();
  await tick();
  assert.deepEqual(loadedRels, ['notes.md']);
  assert.equal(view.elements.previewTitle.textContent, 'notes.md');
  assert.equal(trigger.classList.contains('pv-empty'), false);
  assert.equal(trigger.classList.contains('is-active'), true);
  assert.equal(view.elements.sourcePre.textContent, 'Restored preview body');
  view.dispose();
});

test('openAndReloadDocument fences intent across open-list POST await and open-files skips unchanged stat publishes', async () => {
  const doc = createFakeDocument();
  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  const stripHost = doc.createElement('div');
  const openGates = new Map();
  let stateChanges = 0;
  const api = createApiClient({
    fetchImpl: async (path, init = {}) => {
      if (path === '/api/preview/open' && init.method === 'POST') {
        const body = JSON.parse(init.body);
        const gate = Promise.withResolvers();
        openGates.set(body.rel, gate);
        await gate.promise;
        return jsonResponse({ item: { id: `id-${body.rel}`, rel: body.rel, name: body.name, rev: 1 }, rev: 1, items: [] });
      }
      return jsonResponse({ items: [] });
    },
  });
  const browser = createFileBrowser({ api });
  const openFiles = createOpenFilesController({ api, onStateChange: () => { stateChanges++; } });
  const reloader = createPreviewReloadController();
  const prepared = [];
  const view = mountFilesPreviewView({
    filesContainer: filesHost, previewContainer: previewHost, openStripContainer: stripHost,
    browser, openFiles, reloader, document: doc,
    loadFileSource: async (rel) => { prepared.push(rel); return { kind: 'text', rel, name: rel, text: `body:${rel}` }; },
  });
  // Start Open A, then Open B before A's open-list POST resolves. B resolves first, then A resolves late.
  const pA = view.openAndReloadDocument('a.txt', 'a.txt');
  await tick();
  const pB = view.openAndReloadDocument('b.txt', 'b.txt');
  await tick();
  openGates.get('b.txt').resolve();
  await pB;
  assert.equal(view.activeDocument?.rel, 'b.txt');
  openGates.get('a.txt').resolve();
  const resA = await pA;
  assert.equal(resA.status, 'superseded');
  assert.equal(view.activeDocument?.rel, 'b.txt', 'late open A never supersedes B');
  assert.deepEqual(prepared, ['b.txt'], 'superseded open A never starts prepare');

  // Identical stat ticks must not re-publish openFiles state (#12).
  openFiles.applyWatchSnapshot({ rev: 2, items: [{ id: 'id-b.txt', rel: 'b.txt', name: 'b.txt', rev: 1 }], last_active_id: 'id-b.txt' });
  openFiles.setLoadedMetadata('id-b.txt', { ver: 'v1', meta: 'm1' });
  const before = stateChanges;
  await openFiles.checkUpdates(async () => ({ states: { 'id-b.txt': { status: 'ok', ver: 'v1', meta: 'm1' } } }));
  assert.equal(stateChanges, before, 'unchanged disk evidence publishes zero state updates');
  await openFiles.checkUpdates(async () => ({ states: { 'id-b.txt': { status: 'ok', ver: 'v2', meta: 'm1' } } }));
  assert.equal(stateChanges, before + 1, 'changed disk evidence publishes once');
  view.dispose();
});

test('disposing a mounted preview fences both a late staged source and a pending open POST', async (t) => {
  const doc = createSharedFakeDocument();
  const filesHost = doc.createElement('div');
  const previewHost = doc.createElement('div');
  const frame = doc.createElement('iframe');
  frame.setAttribute('id', 'preview-frame');
  previewHost.appendChild(frame);
  doc.body.append(filesHost, previewHost);
  const staged = Promise.withResolvers(), lateSource = Promise.withResolvers();
  const posted = Promise.withResolvers(), latePost = Promise.withResolvers();
  const loads = [], disposed = [], commits = [], current = [], translated = [], reads = [];
  let view;
  const openFiles = {
    async open(rel) {
      if (rel === 'c.html') { posted.resolve(); await latePost.promise; }
      return { item: { id: rel, rev: 1 } };
    },
    setCurrent(item) { current.push(item?.id); },
  };
  const reloader = createPreviewReloadController({ onCommit(artifact, context) {
    commits.push([artifact, context]);
    view.renderPreviewContent();
  } });
  view = mountFilesPreviewView({
    filesContainer: filesHost, previewContainer: previewHost, browser: { loadDir() {} }, openFiles, reloader,
    readingSync: { flush() {}, loadDocument(rel) { reads.push(rel); } },
    async loadFileSource(rel, { signal }) {
      loads.push(rel);
      if (rel === 'b.html') { staged.resolve(signal); await lateSource.promise; }
      return { kind: 'frame', url: `/api/raw/fixture/${rel}`, dispose() { disposed.push(rel); } };
    },
  });
  t.after(() => { view.dispose(); lateSource.resolve(); latePost.resolve(); });
  view.setTranslateController({ setDocument: (artifact) => translated.push(artifact?.rel), subscribeState() {}, allowBoth() {}, canTranslate: () => false });
  const incumbent = await view.openAndReloadDocument('a.html');
  const { previewRoot, previewTitle, previewFrame } = view.elements;
  assert.equal(previewFrame, frame);
  assert.equal(frame.getAttribute('src'), '/api/raw/fixture/a.html');
  const b = view.openAndReloadDocument('b.html');
  const signal = await staged.promise;
  const c = view.openAndReloadDocument('c.html');
  await posted.promise;
  assert.equal(signal.aborted, true);
  assert.deepEqual(current, ['a.html'], 'a staged replacement does not pick the active item');
  assert.equal(previewTitle.textContent, 'a.html');

  view.dispose();
  lateSource.resolve();
  latePost.resolve();
  assert.equal((await b).status, 'superseded');
  assert.equal((await c).status, 'aborted');
  assert.deepEqual(loads, ['a.html', 'b.html'], 'a late POST cannot begin staging');
  assert.deepEqual(disposed, ['a.html', 'b.html'], 'both incumbent and staged asset release exactly once');
  assert.deepEqual(commits.map(([artifact]) => artifact), [incumbent.value]);
  assert.equal(commits[0][1].previous, null);
  assert.equal(reloader.active, incumbent.value, 'the disposed mount never commits a late artifact');
  assert.deepEqual(current, ['a.html']);
  assert.deepEqual(translated, [undefined, 'a.html']);
  assert.deepEqual(reads, ['a.html']);
  assert.equal(view.activeDocument, null);
  assert.equal(previewTitle.textContent, 'a.html', 'no later title write to detached nodes');
  assert.equal(previewRoot.parentNode, null);
  assert.deepEqual([...previewHost.children], [frame]);
  assert.equal(frame.getAttribute('src'), 'about:blank');
});

test('popout shell hoists #filesbar and #pvbar into one #popbar row (no #pop-files-bar or main #popout-stub) and toggles pop-files-off via #fileshide/#filesshow', async () => {
  const { readFile } = await import('node:fs/promises');
  const html = await readFile(new URL('../index.html', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /id="pop-files-bar"/, 'extra #pop-files-bar row must be removed');
  assert.doesNotMatch(html, /id="pop-files-toggle"/, 'legacy #pop-files-toggle must be removed');
  assert.doesNotMatch(html, /id="popout-stub"/, 'floating main-window #popout-stub must be removed');

  const { doc, win } = createFullShellDom();
  doc.body = doc.createElement('body');
  doc.addEventListener = () => {};
  doc.removeEventListener = () => {};
  const main = doc.register('ws-main', 'main');
  main.prepend = (...nodes) => {
    for (const node of [...nodes].reverse()) {
      node.parentNode?.removeChild?.(node);
      node.parentNode = main;
      main.children.unshift(node);
    }
  };
  main.appendChild(doc.getElementById('files-pane'));
  main.appendChild(doc.getElementById('preview-pane'));
  win.location.search = '?pop=1';
  win.location.href = 'http://127.0.0.1:8855/?pop=1';
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  try {
    await tick();

    const popbar = findAll(main, (n) => n.getAttribute?.('id') === 'popbar')[0];
    assert.ok(popbar, '#popbar mounted in #ws-main');
    assert.equal(main.children[0], popbar, '#popbar is first child of #ws-main');
    const filesBar = findAll(popbar, (n) => n.getAttribute?.('id') === 'filesbar')[0];
    const pvBar = findAll(popbar, (n) => n.getAttribute?.('id') === 'pvbar')[0];
    assert.ok(filesBar, '#filesbar hoisted into #popbar');
    assert.ok(pvBar, '#pvbar hoisted into #popbar');
    const filesHide = findAll(filesBar, (n) => n.getAttribute?.('id') === 'fileshide')[0];
    const filesShow = findAll(pvBar, (n) => n.getAttribute?.('id') === 'filesshow')[0];
    assert.ok(filesHide, '#fileshide exists inside #filesbar');
    assert.ok(filesShow, '#filesshow exists inline inside #pvbar');
    assert.equal(pvBar.children[0], filesShow, '#filesshow is far-left inline child of #pvbar');
    assert.equal(doc.body.classList.contains('pop'), true);
    assert.equal(doc.body.classList.contains('pop-files-off'), false);

    filesHide.click();
    assert.equal(doc.body.classList.contains('pop-files-off'), true);
    filesShow.click();
    assert.equal(doc.body.classList.contains('pop-files-off'), false);
  } finally {
    shell.dispose();
  }
});

test('#winstrip renders teal ⌂ menu button leftmost (no 菜单 text in strip), handles launcher window without duplicating menu, and adds .on/.bell classes', async () => {
  const { doc, win } = createFullShellDom();
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/tmux/windows') {
        return jsonResponse({
          ok: true,
          ws: [
            { i: 0, active: false, bell: false, name: 'menu', launcher: true },
            { i: 1, active: true, bell: false, name: 'fix-tmux' },
            { i: 2, active: false, bell: true, name: 'paper-build' },
          ],
        });
      }
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  try {
    await tick();
    await tick();

    const stripEl = doc.getElementById('winstrip');
    const menuEl = doc.getElementById('winstrip-menu');
    const btns = findAll(stripEl, (n) => n.tagName === 'BUTTON');
    assert.equal(btns.length, 3, 'launcher window is not duplicated by synthetic menu button');
    assert.equal(btns[0].textContent, '⌂');
    assert.equal(btns[0].classList.contains('wmenu'), true);
    assert.equal(btns[0].getAttribute('title'), '窗口菜单');
    assert.equal(btns.some((b) => b.textContent.includes('菜单')), false, 'no 菜单 text in #winstrip');
    assert.equal(btns[1].classList.contains('on'), true);
    assert.equal(btns[1].classList.contains('is-active'), true);
    assert.equal(btns[2].classList.contains('bell'), true);
    assert.equal(btns[2].classList.contains('is-alert'), true);

    const menuRows = findAll(menuEl, (n) => n.tagName === 'BUTTON');
    assert.equal(menuRows.length, 3);
    assert.equal(menuRows[0].classList.contains('wm-menu'), true);
    assert.equal(menuRows[0].children[0].textContent, '⌂');
    assert.equal(menuRows[0].children[1].textContent, '菜单');
    assert.equal(menuRows[2].children.some((c) => c.textContent === '🔔'), true);
  } finally {
    shell.dispose();
  }
});

test('#winstrip and #winstrip-menu render client & dual-Claude-mode indicators, tooltips, classes, and data-mode with zero innerHTML writes', async () => {
  const { doc, win } = createFullShellDom();
  const api = createApiClient({
    fetchImpl: async (path) => {
      if (path === '/api/tmux/windows') {
        return jsonResponse({
          ok: true,
          ws: [
            { i: 0, active: false, bell: false, name: 'menu', launcher: true },
            { i: 1, active: true, bell: false, name: 'alpha', title: 'Alpha session', mode: 'claude-gw' },
            { i: 2, active: false, bell: false, name: 'beta', title: 'Beta direct', mode: 'claude-direct' },
            { i: 3, active: false, bell: true, name: 'gamma', title: 'Gamma codex', mode: 'codex' },
            { i: 4, active: false, bell: false, name: 'delta', title: 'Delta agy', mode: 'agy' },
            { i: 5, active: false, bell: false, name: 'htop', title: 'htop', mode: 'tool' },
            { i: 6, active: false, bell: false, name: 'plain', title: 'plain' },
            { i: 7, active: false, bell: false, name: 'locachy-shutdown-sequence', title: 'locachy-shutdown-sequence', mode: 'claude-gw' },
            { i: 8, active: false, bell: false, name: 'alpha beta gamma delta epsilon zeta eta theta iota kappa', title: 'Long title', mode: 'claude-gw' },
          ],
        });
      }
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
      return jsonResponse({});
    },
  });

  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => createFakeEventSource(url),
  });
  try {
    await tick();
    await tick();

    const stripEl = doc.getElementById('winstrip');
    const menuEl = doc.getElementById('winstrip-menu');
    const stripBtns = findAll(stripEl, (n) => n.tagName === 'BUTTON');
    const menuBtns = findAll(menuEl, (n) => n.tagName === 'BUTTON');
    assert.equal(stripBtns.length, 9);
    assert.equal(menuBtns.length, 9);

    const triggerEl = doc.getElementById('winstrip-trigger');

    // Launcher window has no mode class or data-mode attribute.
    assert.equal(stripBtns[0].getAttribute('data-mode'), null);
    assert.equal(menuBtns[0].getAttribute('data-mode'), null);
    assert.equal(findAll(menuBtns[0], (n) => n.classList.contains('wm-mode')).length, 0);

    const expected = [
      { idx: 1, mode: 'claude-gw', badge: 'UCP', tip: '1: [Claude · UCP] Alpha session', stripTitle: 'alpha', name: 'Alpha session' },
      { idx: 2, mode: 'claude-direct', badge: '直连', tip: '2: [Claude · 直连] Beta direct', stripTitle: 'beta', name: 'Beta direct' },
      { idx: 3, mode: 'codex', badge: 'Codex', tip: '3: [Codex · 直连] Gamma codex', stripTitle: 'gamma', name: 'Gamma codex' },
      { idx: 4, mode: 'agy', badge: 'AGY', tip: '4: [AGY · 直连] Delta agy', stripTitle: 'delta', name: 'Delta agy' },
      { idx: 5, mode: 'tool', badge: '工具', tip: '5: [工具] htop', stripTitle: 'htop', name: 'htop' },
    ];

    for (const item of expected) {
      const btn = stripBtns.find((b) => b.getAttribute('data-win-index') === String(item.idx));
      assert.equal(btn.children.length, 2);
      const lead = btn.children[0];
      assert.equal(lead.classList.contains('wt-lead'), true);
      assert.equal(lead.children.length, 2);
      assert.equal(lead.children[0].classList.contains('wt-idx'), true);
      assert.equal(lead.children[0].textContent, String(item.idx));
      assert.equal(lead.children[1].classList.contains('wt-mode'), true);
      assert.equal(lead.children[1].textContent, item.badge);
      assert.equal(btn.children[1].classList.contains('wt-title'), true);
      assert.deepEqual(btn.children[1].children.map((c) => c.textContent), [item.stripTitle]);
      assert.equal(btn.getAttribute('title'), item.tip);
      assert.equal(btn.getAttribute('data-mode'), item.mode);
      assert.equal(btn.classList.contains(`mode-${item.mode}`), true);
      assert.equal(btn.innerHTMLWrites, 0);

      const mBtn = menuBtns.find((b) => b.getAttribute('data-win-index') === String(item.idx));
      assert.equal(mBtn.getAttribute('title'), item.tip);
      assert.equal(mBtn.getAttribute('data-mode'), item.mode);
      assert.equal(mBtn.classList.contains(`mode-${item.mode}`), true);
      assert.equal(mBtn.children[0].classList.contains('wm-idx'), true);
      assert.equal(mBtn.children[1].classList.contains('wm-mode'), true);
      assert.equal(mBtn.children[1].classList.contains(`mode-${item.mode}`), true);
      assert.equal(mBtn.children[1].textContent, item.badge);
      assert.equal(mBtn.children[1].innerHTMLWrites, 0);
      assert.equal(mBtn.children[2].classList.contains('wm-name'), true);
      assert.equal(mBtn.children[2].textContent, item.name);
      assert.equal(mBtn.innerHTMLWrites, 0);
    }

    // Compact trigger mirrors stacked index/mode layout + caret cleanly.
    assert.equal(triggerEl.getAttribute('data-mode'), 'claude-gw');
    assert.equal(triggerEl.children[0].classList.contains('wt-lead'), true);
    assert.equal(triggerEl.children[0].children[0].classList.contains('wt-idx'), true);
    assert.equal(triggerEl.children[0].children[0].textContent, '1');
    assert.equal(triggerEl.children[0].children[1].classList.contains('wt-mode'), true);
    assert.equal(triggerEl.children[0].children[1].textContent, 'UCP');
    assert.equal(triggerEl.children[triggerEl.children.length - 1].classList.contains('wt-car'), true);

    // Plain window without mode keeps clean index+title and omits .wt-mode / .wm-mode.
    const plainBtn = stripBtns.find((b) => b.getAttribute('data-win-index') === '6');
    const plainMenuBtn = menuBtns.find((b) => b.getAttribute('data-win-index') === '6');
    assert.equal(plainBtn.children[0].classList.contains('wt-lead'), true);
    assert.equal(plainBtn.children[0].children.length, 1);
    assert.equal(plainBtn.children[0].children[0].textContent, '6');
    assert.equal(plainBtn.children[1].classList.contains('wt-title'), true);
    assert.deepEqual(plainBtn.children[1].children.map((c) => c.textContent), ['plain']);
    assert.equal(plainBtn.getAttribute('title'), '6: plain');
    assert.equal(plainBtn.getAttribute('data-mode'), null);
    assert.equal(plainMenuBtn.getAttribute('data-mode'), null);
    assert.equal(findAll(plainBtn, (n) => n.classList.contains('wt-mode')).length, 0);
    assert.equal(findAll(plainMenuBtn, (n) => n.classList.contains('wm-mode')).length, 0);

    // Medium and ultra-long titles split cleanly onto two balanced .wt-line rows without skipping middle tokens.
    const splitBtn = stripBtns.find((b) => b.getAttribute('data-win-index') === '7');
    assert.deepEqual(splitBtn.children[1].children.map((c) => c.textContent), ['locachy-shutdown-', 'sequence']);
    const longBtn = stripBtns.find((b) => b.getAttribute('data-win-index') === '8');
    assert.deepEqual(longBtn.children[1].children.map((c) => c.textContent), ['alpha beta gamma', 'delta epsilon zeta eta theta iota kappa']);

    // Zero innerHTML writes across all rendered nodes.
    for (const node of [...findAll(stripEl, () => true), ...findAll(menuEl, () => true), ...findAll(triggerEl, () => true)]) {
      assert.equal(node.innerHTMLWrites, 0);
    }
  } finally {
    shell.dispose();
  }
});

test('#winstrip permanent window 0 menu button opens popup from work window, stays no-op when window 0 active, and shows compact on gaps', async () => {
  const { doc, win } = createFullShellDom();
  let win0Active = false;
  const calls = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      calls.push({ path, body });
      if (path === '/api/tmux/windows') {
        return jsonResponse({
          ok: true,
          ws: [
            { i: 0, active: win0Active, bell: false, name: 'menu', launcher: true },
            { i: 1, active: !win0Active, bell: false, name: 'work-a' },
            { i: 3, active: false, bell: false, name: 'work-c' },
          ],
        });
      }
      if (path === '/api/tmux/menu') return jsonResponse({ ok: true });
      if (path === '/api/tmux/select') return jsonResponse({ ok: true });
      if (path === '/api/preview/open') return jsonResponse({ rev: 1, last_active_id: null, items: [] });
      if (path.startsWith('/api/files?')) return jsonResponse({ items: [] });
      return jsonResponse({});
    },
  });

  const watchStreams = [];
  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: [] },
    renderers: {},
    socketFactory: (url) => ({ url, readyState: 1, send() {}, close() {} }),
    watchFactory: (url) => {
      const es = createFakeEventSource(url);
      watchStreams.push(es);
      return es;
    },
  });
  try {
    await tick();
    await tick();
    const stripEl = doc.getElementById('winstrip');
    const btns = findAll(stripEl, (n) => n.tagName === 'BUTTON');
    const menuBtn = btns.find((b) => b.getAttribute('data-action') === 'tmux-menu');
    const compactBtn = btns.find((b) => b.getAttribute('data-action') === 'tmux-compact');
    assert.ok(menuBtn, 'permanent window 0 renders as tmux-menu button');
    assert.ok(compactBtn, 'gap in [1, 3] with permanent window 0 surfaces compact button');

    // Clicking ⌂ while on work window 1 opens popup via /api/tmux/menu (NOT /api/tmux/select {i:0}).
    menuBtn.click();
    await tick();
    await tick();
    assert.equal(calls.filter((c) => c.path === '/api/tmux/menu').length, 1);
    assert.equal(calls.filter((c) => c.path === '/api/tmux/select').length, 0);

    // When window 0 becomes active via SSE watch update, clicking ⌂ does not fire another /api/tmux/menu POST.
    win0Active = true;
    const tmuxEs = watchStreams.find((es) => String(es.url).includes('/api/tmux/watch'));
    assert.ok(tmuxEs, 'expected tmux watch EventSource');
    tmuxEs.emit('message', {
      data: JSON.stringify({
        type: 'windows',
        ok: true,
        ws: [
          { i: 0, active: true, bell: false, name: 'menu', launcher: true },
          { i: 1, active: false, bell: false, name: 'work-a' },
          { i: 3, active: false, bell: false, name: 'work-c' },
        ],
      }),
    });
    await tick();
    const apiBefore = calls.filter((c) => c.path === '/api/tmux/menu').length;
    const menuAfter = findAll(stripEl, (n) => n.getAttribute('data-action') === 'tmux-menu')[0];
    assert.equal(menuAfter.classList.contains('is-active'), true);
    menuAfter.click();
    await tick();
    assert.equal(calls.filter((c) => c.path === '/api/tmux/menu').length, apiBefore);
  } finally {
    shell.dispose();
  }
});
