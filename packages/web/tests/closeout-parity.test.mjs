import assert from 'node:assert/strict';
import test from 'node:test';
import { snapshotExitLayout } from '../entries/app-lifecycle.js';
import { createDetachedPanelShell } from '../entries/detached-panel-entry.js';
import { createWorkspaceShell } from '../entries/main-entry.js';
import { createExplainerController, createExplainWatchHub } from '../explainer/panel.js';
import { createFileBrowser } from '../files/browser.js';
import { createPreviewReloadController } from '../preview/reload.js';
import { createApiClient } from '../shared/api.js';
import { createFigureMirrors } from '../translate/figure-mirrors.js';
import { createTranslationFind } from '../translate/find.js';
import { mountFilesPreviewView } from '../views/files-preview-view.js';
import { getSharedScreenSnapshot, invalidateScreenSnapshot } from '../terminal/surface.js';
import { createTerminalSession } from '../terminal/session.js';
import { createTmuxPoller } from '../terminal/tmux-poller.js';
import { createFakeDocument, createFakeEventSource, createFakeTimers, createFakeWebSocket, createFakeWindow, jsonResponse, tick } from './helpers/fake-dom.mjs';

const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };

function shellOptions(doc, win) {
  return { document: doc, window: win, renderers: {}, watchFactory: createFakeEventSource,
    socketFactory: (url) => createFakeWebSocket(url) };
}

test('401 adds one in-place login banner; forbidden does not and neither navigates', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const original = win.location.href;
  const sentinel = doc.register('active-reading-position');
  const api = createApiClient({ fetchImpl: async (url) => jsonResponse({}, url === '/forbidden' ? 403 : url.startsWith('/expired') ? 401 : 200) });
  const shell = await createWorkspaceShell({ ...shellOptions(doc, win), api, capabilities: { bundles: [] } });
  t.after(() => shell.dispose());
  assert.equal((await api.getJson('/forbidden')).status, 403);
  assert.equal(doc.getElementById('authbar'), null);
  assert.equal((await api.getJson('/expired')).kind, 'auth');
  const bar = doc.getElementById('authbar');
  assert.equal(bar.textContent, '登录已过期，后续请求均会失败：重新登录');
  assert.equal(bar.querySelector('a').getAttribute('href'), '/login');
  assert.equal(api.guard({ status: 401 }), true);
  await api.getJson('/expired-again');
  assert.deepEqual(doc.querySelectorAll('#authbar'), [bar]);
  assert.equal(win.location.href, original);
  assert.equal(sentinel.isConnected, true);
  shell.dispose();
  assert.equal(doc.getElementById('authbar'), null);

  const rawApi = createApiClient({ fetchImpl: async () => jsonResponse({}) });
  const rawShell = await createWorkspaceShell({ ...shellOptions(doc, win), api: rawApi, capabilities: { bundles: [] } });
  t.after(() => rawShell.dispose());
  assert.equal(rawApi.guard({ status: 403 }), false);
  assert.equal(doc.getElementById('authbar'), null);
  assert.equal(rawApi.guard({ status: 401 }), true);
  assert.equal(doc.getElementById('authbar').querySelector('a').getAttribute('href'), '/login');
});

test('svcpop opens synchronously to ?win=svc&v=…; the detached window opens only that pane', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  doc.register('optional-panels');
  doc.register('toggle-control-panel', 'button');
  doc.register('control-panel-pane');
  const capabilities = { bundles: ['control-panel', 'voice'] };
  const api = createApiClient({ fetchImpl: async () => jsonResponse({}) });
  const main = await createWorkspaceShell({ ...shellOptions(doc, win), api, capabilities });
  t.after(() => main.dispose());
  doc.getElementById('toggle-control-panel').click();
  const panel = main.mountedViews.get('control-panel');
  panel.show('hosts');
  win.open = () => null;
  doc.getElementById('svcpop').click();
  assert.equal(panel.active, true, 'a blocked window must not close the main pane');
  let target;
  win.open = (start, name, features) => {
    assert.equal(start, 'about:blank');
    assert.equal(name, '_blank');
    assert.match(features, /^popup,/);
    return { location: { replace: (url) => { target = new URL(url); } } };
  };
  doc.getElementById('svcpop').click();
  assert.equal(target.search, '?win=svc&v=hosts');
  assert.equal(panel.active, false);

  const separate = createFakeDocument();
  const popup = createFakeWindow({ document: separate });
  popup.location.search = target.search;
  separate.register('optional-panels');
  separate.register('control-panel-pane');
  let closes = 0;
  popup.close = () => closes++;
  const detached = await createDetachedPanelShell({ document: separate, window: popup, api, capabilities });
  t.after(() => detached.dispose());
  assert.equal(detached.windowKind, 'svc');
  assert.equal(detached.panel.view, 'hosts');
  assert.equal(detached.panel.active, true);
  assert.equal(separate.getElementById('svcpop'), null);
  assert.equal(separate.title, '服务 · 主机');
  separate.dispatch('keydown', { key: 'Escape' });
  await tick();
  assert.equal(detached.retired, true);
  assert.equal(closes, 1);
});

test('clicking an iCloud file rechecks server metadata after open, including pop-out acknowledgement', async (t) => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  let cloud = true;
  let reads = 0;
  let view;
  const browser = createFileBrowser({ api: { async getJson(path) {
    assert.equal(path, `/api/files?rel=&sort=${browser.state.sort}`);
    reads++;
    return { ok: true, data: { items: [{ name: 'note.txt', cloud }] } };
  } }, onStateChange: (state) => view?.renderFiles(state) });
  view = mountFilesPreviewView({ document: doc, window: win, filesContainer: doc.register('files'),
    previewContainer: doc.register('preview'), browser, openFiles: { state: {}, open: () => assert.fail('expected pop-out') },
    reloader: createPreviewReloadController() });
  t.after(() => view.dispose());
  await browser.loadDir('');
  const row = () => doc.querySelector('button[data-rel="note.txt"]');
  const icon = () => row().querySelector('.ws-file-icon').textContent;
  let ack = Promise.withResolvers();
  view.setOpenInterceptor((rel, name, opts) => {
    assert.deepEqual([rel, name, opts.cloud], ['note.txt', 'note.txt', true]);
    return ack.promise;
  });
  assert.equal(icon(), '☁️');
  row().click();
  await settle();
  assert.equal(reads, 1, 'do not recheck before the document open/ack');
  ack.resolve(true);
  await settle();
  assert.equal(reads, 2);
  assert.equal(icon(), '☁️', 'a failed download cannot clear the cloud icon');
  ack = Promise.withResolvers();
  row().click();
  cloud = false;
  ack.resolve(true);
  await settle();
  assert.equal(reads, 3);
  assert.equal(icon(), '📄');
});

test('figure mirrors clone once per visible asset, reuse slots, and follow raster replacement', () => {
  const doc = createFakeDocument();
  const flow = doc.register('flow');
  let mutate;
  let disconnected = false;
  const win = { MutationObserver: class { constructor(cb) { mutate = cb; } observe() {} disconnect() { disconnected = true; } } };
  let visible = true;
  const ctl = createFigureMirrors({ document: doc, window: win, flow, isVisible: () => visible });
  const element = (tag, cls) => Object.assign(doc.createElement(tag), { className: cls });
  const block = element('div', 'tp-blk');
  const source = element('div', 'tp-src');
  const slot = element('div', 'tp-figslot');
  const box = element('div', 'tp-assetbox');
  let copies = 0;
  const asset = () => Object.assign(element('svg', 'tp-asset'), { cloneNode() { copies++; return element('svg', ''); } });
  const raster = asset();
  box.appendChild(raster);
  source.appendChild(slot);
  block.append(source, box);
  flow.appendChild(block);
  ctl.attach();
  assert.equal(copies, 0, 'narrow layout must not clone');
  flow.clientWidth = 720;
  ctl.refresh();
  assert.equal(copies, 1);
  assert.equal(slot.firstChild.className, 'tp-mirror');
  assert.equal(ctl.sourceFor(slot), raster);
  mutate([{ target: box, addedNodes: [raster], removedNodes: [] }]);
  assert.equal(copies, 1);
  visible = false;
  ctl.refresh();
  const vector = asset();
  box.replaceChildren(vector);
  mutate([{ target: box, addedNodes: [vector], removedNodes: [raster] }]);
  assert.equal(copies, 1, 'hidden layout must not clone');
  visible = true;
  ctl.refresh();
  assert.equal(copies, 2);
  assert.equal(ctl.sourceFor(slot), vector);
  assert.deepEqual(flow.querySelectorAll('.tp-asset'), [vector]);
  ctl.reset();
  assert.equal(slot.firstChild, null);
  assert.equal(disconnected, true);
});

test('translation find spans formatted runs, searches both languages and unpainted pages, and closes cleanly', () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  win.CSS = { highlights: new Map() };
  win.Highlight = class extends Set { constructor(...ranges) { super(ranges); } };
  const timers = createFakeTimers();
  const host = doc.register('translation');
  const flow = host.appendChild(doc.createElement('div'));
  const translated = flow.appendChild(doc.createElement('div'));
  const original = translated.appendChild(doc.createElement('div'));
  original.className = 'tp-src';
  const cn = translated.appendChild(doc.createTextNode('本文搜索'));
  const bold = original.appendChild(doc.createElement('strong'));
  const first = bold.appendChild(doc.createTextNode('Regularizer'));
  const second = original.appendChild(doc.createTextNode(' helps'));
  const unpainted = flow.appendChild(doc.createElement('div'));
  doc.createTreeWalker = (root) => {
    const all = (node) => node.nodeType === 3 ? [node] : node.children.flatMap(all);
    const nodes = all(root).map((node) => Object.assign(node, { parentElement: node.parentNode, nodeValue: node.textContent }));
    return { nextNode: () => nodes.shift() ?? null };
  };
  doc.createRange = () => ({
    setStart(node, offset) { this.startContainer = node; this.startOffset = offset; },
    setEnd(node, offset) { this.endContainer = node; this.endOffset = offset; },
  });
  const ctl = createTranslationFind({ document: doc, window: win, host, flow,
    getUnits: () => [{ el: translated }, { kind: 'page', el: unpainted, text: 'A REGULARIZER HELPS on the next page.' }],
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout });
  ctl.open();
  const input = doc.getElementById('tpfindbar').querySelector('input');
  const count = doc.getElementById('tpfindn');
  input.value = 'regularizer helps';
  input.dispatch('input');
  timers.advance(120);
  assert.equal(count.textContent, '1/2');
  const [range] = win.CSS.highlights.get('tpfind-cur');
  assert.equal(range.startContainer, first);
  assert.equal(range.endContainer, second);
  input.dispatch('keydown', { key: 'Enter' });
  assert.equal(count.textContent, '2/2');
  assert.equal(unpainted.classList.contains('tp-find-current'), true);
  input.dispatch('keydown', { key: 'Enter' });
  assert.equal(count.textContent, '1/2');
  input.value = '本文';
  input.dispatch('input');
  timers.advance(120);
  assert.equal([...win.CSS.highlights.get('tpfind-cur')][0].startContainer, cn);
  input.value = 'no matches';
  input.dispatch('input');
  timers.advance(120);
  assert.equal(count.textContent, '无');
  input.value = 'pending search';
  input.dispatch('input');
  input.dispatch('keydown', { key: 'Escape' });
  assert.equal(doc.getElementById('tpfindbar'), null);
  assert.equal(timers.pendingCount, 0);
  assert.equal(win.CSS.highlights.size, 0);
});

test('explainer watch prefers legacy /ws/explain, reconnects with cursor, and falls back to native SSE on unsupported WS', () => {
  const timers = createFakeTimers();
  const sockets = [];
  const streams = [];
  let auth = 0;
  const options = { api: createApiClient({ fetchImpl: async () => jsonResponse({}) }), timers,
    socketFactory: (url) => { const sock = createFakeWebSocket(url); sockets.push(sock); return sock; },
    watchFactory: (url) => { const stream = createFakeEventSource(url); streams.push(stream); return stream; },
    onAuthExpired: () => auth++ };
  const primary = createExplainerController(options);
  assert.equal(sockets[0].url, '/ws/explain');
  sockets[0].open();
  sockets[0].receive(JSON.stringify({ type: 'ping', seq: 12 }));
  sockets[0].serverClose(1006);
  timers.advance(1000);
  assert.equal(sockets[1].url, '/ws/explain?after=12');
  assert.equal(streams.length, 0);
  sockets[1].serverClose(4401);
  timers.advance(15000);
  assert.equal(auth, 1);
  assert.equal(sockets.length, 2);
  primary.close();
  const unsupported = createExplainerController(options);
  sockets[2].serverClose(1006);
  timers.advance(1000);
  assert.equal(streams[0].url, '/api/explain/watch');
  unsupported.close();
  assert.equal(streams[0].closed, true);
});


test('shared Explain/Compute watch resyncs both eids and never resumes the previous epoch cursor', async (t) => {
  for (const transport of ['sse', 'ws']) await t.test(transport, async (t) => {
    const sources = [], sessions = [], reconnect = createFakeTimers();
    const hub = createExplainWatchHub({
      timers: reconnect,
      watchFactory(url) { const source = createFakeEventSource(url); sources.push(source); return source; },
      socketFactory: transport === 'ws' ? (url) => {
        const source = createFakeWebSocket(url); sources.push(source); return source;
      } : undefined,
    });
    const api = createApiClient({ fetchImpl: async (url) => {
      const path = new URL(url, 'https://fixture.invalid');
      if (path.pathname === '/api/explain/session') {
        const eid = path.searchParams.get('eid');
        sessions.push(eid);
        return jsonResponse({ events: [{ id: eid, role: 'assistant', text: `${eid}:${sessions.length}` }], total: 1 });
      }
      return jsonResponse({ jobs: [] });
    } });
    const ctrls = ['main', 'compute'].map((eid) => createExplainerController({ api, eid, watchHub: hub }));
    t.after(() => { ctrls.forEach((ctrl) => ctrl.close()); hub.dispose(); });
    const emit = (source, type, payload, seq) => transport === 'ws'
      ? source.receive(JSON.stringify({ ...payload, type, seq }))
      : source.emit(type, { data: JSON.stringify(payload), lastEventId: seq === undefined ? '' : String(seq) });
    assert.equal(sources.length, 1);
    await Promise.all(ctrls.map((ctrl) => ctrl.refresh({ absorbInitialWatchSync: true })));
    ctrls.forEach((ctrl, i) => ctrl.setDraft(`unsent-${i}`));
    const retired = sources[0];
    emit(retired, 'watch_sync', { bus_epoch: 'old' }, 92);
    await settle();
    assert.deepEqual(sessions, ['main', 'compute'], 'both controllers absorb the first handshake');
    emit(retired, 'explain_job', { eid: 'compute', bus_epoch: 'old', job_id: 'private', status: 'running' }, 99);
    assert.equal(ctrls[0].state.activeJob, null, 'Compute events stay scoped');
    assert.equal(ctrls[1].state.activeJob?.job_id, 'private');

    emit(retired, 'explain_job', { eid: 'compute', bus_epoch: 'new', job_id: 'rollover', status: 'running' }, 1);
    await settle();
    assert.deepEqual(sessions, ['main', 'compute', 'main', 'compute']);
    assert.deepEqual(ctrls.map((ctrl) => ctrl.state.draft), ['unsent-0', 'unsent-1']);
    assert.deepEqual(ctrls.map((ctrl) => ctrl.state.events[0]?.text), ['main:3', 'compute:4']);
    assert.equal(retired.closed, true);
    assert.equal(sources.length, 2);
    const query = (source) => new URL(source.url, 'https://fixture.invalid').searchParams;
    assert.equal(query(sources[1]).get('epoch'), 'new');
    assert.equal(query(sources[1]).has('after'), false);

    // A second reconnect with no delivered cursor must still exclude the old high-water mark.
    if (transport === 'ws') sources[1].serverClose(1006);
    else { sources[1].readyState = 2; sources[1].emit('error'); }
    reconnect.advance(15000);
    assert.equal(sources.length, 3);
    assert.equal(query(sources[2]).get('epoch'), 'new');
    assert.equal(query(sources[2]).has('after'), false);
  });
});


test('exit diagnostics distinguish rendered pages, document totals and translation mode', () => {
  const doc = createFakeDocument();
  for (const name of ['svg', 'svg', 'div']) doc.body.appendChild(doc.createElement(name));
  doc.body.querySelector('div').className = 'tp-unit';
  doc.getElementsByTagName = (tag) => doc.querySelectorAll(tag);
  const pdf = { numPages: 9, container: doc.createElement('div') };
  for (let i = 0; i < 9; i++) {
    const page = doc.createElement('img');
    page.className = 'pdfpage';
    if (i < 3) page.setAttribute('src', `page-${i}.svg`);
    pdf.container.appendChild(page);
  }
  const state = { document: doc, window: { performance: { memory: { usedJSHeapSize: 11.6 * 1048576 } } },
    file: 'article.pdf', pane: 'preview', preview: { pdfView: pdf },
    translate: { isOn: () => true, showMode: () => 'both' } };
  assert.deepEqual(snapshotExitLayout(state), { file: 'article.pdf', pane: 'preview', view: 'both',
    pages: 3, pages_total: 9, elements: doc.getElementsByTagName('*').length, svgs: 2, units: 1, heap_mb: 12 });
  assert.equal(snapshotExitLayout({ ...state, translate: null }).view, 'pdf');
  assert.equal(snapshotExitLayout({ preview: { activeDocument: { markdown: true } }, file: 'article.md' }).view, 'md');
});

test('screenSnapshot caches text/style/links per frame with independent dirtiness channels', () => {
  let textReads = 0, styleReads = 0, linkReads = 0;
  let linkTarget = 'https://example.test/one';
  let bgVal = 42;
  const term = {
    rows: 2, cols: 4,
    buffer: {
      active: {
        viewportY: 0,
        getLine(y) {
          return {
            translateToString() { textReads += 1; return `row-${y}`; },
            getCell() {
              styleReads += 1;
              return { isBgDefault: () => false, isBgRGB: () => false, isBgPalette: () => true, getBgColor: () => bgVal };
            },
          };
        },
      },
    },
    _core: {
      _linkProviderService: {
        linkProviders: [{ provideLinks(y1, cb) { linkReads += 1; cb([{ text: `${linkTarget}#${y1}`, range: { start: { x: 1, y: y1 }, end: { x: 4, y: y1 } } }]); } }],
      },
      linkifier: { _removeIntersectingLinks() {} },
    },
  };
  const snap = getSharedScreenSnapshot(term);
  assert.equal(snap.textAt(0), 'row-0');
  assert.equal(snap.textAt(0), 'row-0');
  assert.equal(textReads, 1, 'second textAt reuses cached frame read');
  assert.deepEqual(snap.bgKeysAt(0), ['p42', 'p42', 'p42', 'p42']);
  assert.equal(styleReads, 4);
  assert.equal(snap.linksAt(0)[0].text, 'https://example.test/one#1');
  assert.equal(linkReads, 1);

  // Changing OSC-8 link target without changing text: invalidating links refreshes links only.
  linkTarget = 'https://example.test/two';
  invalidateScreenSnapshot(term, { text: false, style: false, links: true, start: 0, end: 0 });
  assert.equal(snap.textAt(0), 'row-0');
  assert.equal(textReads, 1);
  assert.equal(snap.linksAt(0)[0].text, 'https://example.test/two#1');
  assert.equal(linkReads, 2);

  // Changing highlight style without changing text: invalidating style refreshes bgKeysAt only.
  bgVal = 99;
  invalidateScreenSnapshot(term, { text: false, style: true, links: false, start: 0, end: 0 });
  assert.deepEqual(snap.bgKeysAt(0), ['p99', 'p99', 'p99', 'p99']);
  assert.equal(textReads, 1);
});

test('createTerminalSession fences late verifyAuth after disconnect() when no live socket exists', async () => {
  const gate = Promise.withResolvers();
  let authExpired = 0;
  const timers = createFakeTimers();
  const sockets = [];
  const session = createTerminalSession({
    autoReconnect: true,
    socketFactory: (url) => { const s = createFakeWebSocket(url); sockets.push(s); return s; },
    verifyAuth: () => gate.promise,
    onAuthExpired: () => { authExpired += 1; },
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
  });
  session.connect();
  const closing = sockets[0].onclose({ code: 1006 });
  // disconnect() while socket is already null must advance the lifetime fence.
  session.disconnect();
  gate.resolve({ status: 401, kind: 'auth' });
  await closing;
  timers.advance(30_000);
  assert.equal(authExpired, 0, 'disconnected lifetime ignores late 401');
  assert.equal(sockets.length, 1, 'disconnected lifetime does not schedule reconnect');
});

test('tmux SSE fences stale GETs and manual refresh joins the post-resync read', async (t) => {
  const reads = [], lists = [];
  let source = null;
  const poller = createTmuxPoller({
    fetchWindows({ signal }) { const read = { ...Promise.withResolvers(), signal }; reads.push(read); return read.promise; },
    onList: (ws) => lists.push(ws.map((w) => w.name)),
    watchUrl: '/api/tmux/watch',
    watchFactory: (url) => { source = createFakeEventSource(url); return source; },
  });
  t.after(() => poller.dispose());
  const result = (name) => ({ ok: true, data: { ok: true, ws: [{ i: 1, name }] } });
  poller.kick();
  const joinedStale = poller.refresh();
  assert.equal(reads.length, 1);
  source.emit('open');
  source.emit('message', { data: JSON.stringify(result('fresh-sse').data) });
  source.emit('resync', { data: '{}' });
  const joinedFresh = poller.refresh();
  assert.equal(reads[0].signal.aborted, true);
  assert.equal(reads.length, 1, 'an older read retains the flight until it settles');
  reads[0].resolve(result('stale-get'));
  assert.equal(await joinedStale, null);
  assert.deepEqual(lists, [['fresh-sse']]);
  assert.equal(reads.length, 2);
  const fresh = result('resync-get');
  reads[1].resolve(fresh);
  assert.equal(await joinedFresh, fresh);
  assert.deepEqual(lists, [['fresh-sse'], ['resync-get']]);
  assert.equal(reads.length, 2, 'manual refresh joined instead of requesting a third GET');
});
