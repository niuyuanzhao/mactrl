import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createFolder, createSessionInFolder, fileDownloadUrl, mountFileActions, uploadFileStream, uploadFiles } from '../files/actions.js';
import { createOpenFilesController } from '../preview/open-files.js';
import { createFakeDocument, tick } from './helpers/fake-dom.mjs';

function fakeXhr(status, body) {
  const xhr = {
    upload: {},
    open(method, url) { xhr.method = method; xhr.url = url; },
    send(payload) {
      xhr.payload = payload;
      xhr.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 200 });
      xhr.upload.onprogress?.({ lengthComputable: true, loaded: 200, total: 200 });
      xhr.status = status;
      xhr.responseText = body;
      queueMicrotask(() => (status === 0 ? xhr.onerror() : xhr.onload()));
    },
  };
  return xhr;
}

test('upload streams the File as the raw body to the legacy path/name route with progress', async () => {
  const progress = [];
  let made;
  const file = { name: 'big file.bin', size: 2 * 1024 ** 3 };
  const res = await uploadFileStream({
    file, dir: 'papers/2026', onProgress: (p) => progress.push(p),
    xhrFactory: () => { made = fakeXhr(200, '{"ok":true,"name":"big file (1).bin"}'); return made; },
  });
  assert.equal(made.method, 'POST');
  assert.equal(made.url, '/api/upload?path=papers%2F2026&name=big+file.bin');
  assert.equal(made.payload, file, 'the File object itself is streamed, never read into memory');
  assert.deepEqual(progress, [25, 100]);
  assert.equal(res.ok, true);
  assert.equal(res.data.name, 'big file (1).bin');
  const bad = await uploadFileStream({ file, dir: '', xhrFactory: () => fakeXhr(413, '{"ok":false,"error":"too_large"}') });
  assert.deepEqual([bad.ok, bad.status, bad.data.error], [false, 413, 'too_large']);
  const dropped = await uploadFileStream({ file, dir: '', xhrFactory: () => fakeXhr(0, '') });
  assert.equal(dropped.ok, false);
});

test('uploadFiles reports partial failures, resets progress and reloads only the still-current folder', async () => {
  const progress = [];
  const reloads = [];
  const outcome = await uploadFiles({
    files: [{ name: 'a' }, { name: 'b' }, { name: 'c' }],
    dir: 'x',
    upload: async ({ file }) => (file.name === 'b' ? { ok: false, status: 500, data: { error: 'disk' } } : { ok: true }),
    onProgress: (p) => progress.push(p),
    reload: async (d) => reloads.push(d),
  });
  assert.equal(outcome.message, '2 个已上传，1 个失败：b (disk)');
  assert.deepEqual(progress, [null]);
  assert.deepEqual(reloads, ['x']);
  const moved = await uploadFiles({ files: [{ name: 'a' }], dir: 'x', upload: async () => ({ ok: true }), isCurrentDir: () => false, reload: async (d) => reloads.push(d) });
  assert.equal(moved.message, '已上传 1 个文件');
  assert.deepEqual(reloads, ['x']);
});

test('folder and session actions map legacy failure reasons and never claim success on error', async () => {
  const calls = [];
  const api = {
    async postJson(path, body) {
      calls.push([path, body]);
      if (body.name === 'dup') return { ok: true, status: 200, data: { ok: false, why: 'exists' } };
      if (path === '/api/sessions/new') return { ok: false, status: 404, kind: 'http', data: null };
      return { ok: true, status: 200, data: { ok: true } };
    },
  };
  assert.deepEqual(await createFolder(api, 'a', 'new'), { ok: true, message: '已创建文件夹：new' });
  assert.deepEqual(await createFolder(api, 'a', 'dup'), { ok: false, message: '未能确认创建文件夹：该目录中已有同名条目' });
  const session = await createSessionInFolder(api, 'a');
  assert.equal(session.ok, false);
  assert.match(session.message, /尚未加载/);
  assert.deepEqual(calls[0], ['/api/folders', { rel: 'a', name: 'new' }]);
  assert.equal(fileDownloadUrl('dir/a b.pdf'), '/api/file?path=dir%2Fa+b.pdf&dl=1');
});

test('file action bar wires folder form, drag-and-drop upload and refresh', async () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const pane = doc.createElement('aside');
  const notes = [];
  const reloads = [];
  const uploads = [];
  const api = { postJson: async () => ({ ok: true, status: 200, data: { ok: true } }) };
  const bar = mountFileActions({
    container: host, dropTarget: pane, document: doc, api,
    getDir: () => 'docs', reload: async (d) => reloads.push(d), notify: (m) => notes.push(m),
    upload: async ({ file, dir }) => { uploads.push([file.name, dir]); return { ok: true }; },
  });
  host.querySelector('[data-action="new-folder"]').click();
  const form = host.querySelector('form');
  assert.equal(form.hidden, false);
  host.querySelector('[data-role="folder-name"]').value = 'drafts';
  form.dispatch('submit');
  await tick();
  assert.equal(form.hidden, true);
  assert.deepEqual(notes, ['已创建文件夹：drafts']);
  pane.dispatch('dragenter');
  assert.equal(pane.classList.contains('is-dragging'), true);
  pane.dispatch('drop', { dataTransfer: { files: [{ name: 'x.pdf' }] } });
  await tick();
  await tick();
  assert.equal(pane.classList.contains('is-dragging'), false);
  assert.deepEqual(uploads, [['x.pdf', 'docs']]);
  assert.deepEqual(reloads, ['docs', 'docs']);
  bar.dispose();
  assert.equal(pane.listenerCount(), 0);
});

import { formatRelativeTime, mountSessionsList, reattachSession } from '../files/sessions.js';
import { createFakeTimers } from './helpers/fake-dom.mjs';

test('sessions list renders projects, rebuilds only on change, reattaches with legacy body', async () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const timers = createFakeTimers();
  let projects = [
    { rel: 'proj/a', name: 'a', mtime: 1_000, sid: 'abcdef1234', win: 3, title: 'Fix <b>bug</b>' },
    { rel: 'proj/b', name: 'b', mtime: 900, sid: 'zz99', win: null },
  ];
  const posts = [];
  const opened = [];
  const notes = [];
  const api = {
    async getJson(path) { assert.equal(path, '/api/sessions'); return { ok: true, status: 200, data: { projects } }; },
    async postJson(path, body) { posts.push([path, body]); return { ok: true, status: 200, data: { ok: true, mode: 'resumed', i: 4 } }; },
  };
  const list = mountSessionsList({
    container: host, document: doc, api, notify: (m) => notes.push(m), onOpenProject: (rel) => opened.push(rel),
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval, now: () => 1_000_000,
  });
  await list.refresh();
  const items = host.querySelectorAll('.ws-sessions-item');
  assert.equal(items.length, 2);
  assert.equal(items[0].querySelector('[data-action="session-attach"]').textContent, '#3');
  assert.equal(items[1].querySelector('[data-action="session-attach"]').textContent, '恢复');
  assert.equal(items[0].querySelector('.ws-sessions-title').textContent, 'Fix <b>bug</b>');
  assert.equal(host.innerHTMLWrites ?? 0, 0);
  const firstRow = items[0];
  await list.refresh();
  assert.equal(host.querySelectorAll('.ws-sessions-item')[0], firstRow, 'unchanged list keeps DOM');
  items[1].dispatch('click');
  assert.deepEqual(opened, ['proj/b']);
  items[1].querySelector('[data-action="session-attach"]').dispatch('click', { stopPropagation() {} });
  await tick();
  assert.deepEqual(posts, [['/api/sessions/reattach', { rel: 'proj/b', sid: 'zz99' }]]);
  assert.equal(notes.at(-1), '已在终端中恢复 · b');
  projects = [];
  await list.refresh();
  assert.equal(host.querySelector('.ws-sessions-empty').textContent, '没有会话记录');
  list.kick();
  assert.equal(timers.pendingCount, 1);
  list.dispose();
  assert.equal(timers.pendingCount, 0);
});

test('sessions list highlights active open row and switches live windows without sid via tmux/select', async () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const timers = createFakeTimers();
  const projects = [
    { rel: 'proj/open1', name: 'open1', mtime: 800, sid: '', win: 1, active: true, title: 'Fresh window' },
    { rel: 'proj/open4', name: 'open4', mtime: 700, sid: 'sid4', win: 4, title: 'Background window' },
    { rel: 'proj/closed', name: 'closed', mtime: 999, sid: 'sidc' },
  ];
  const posts = [];
  const api = {
    async getJson() { return { ok: true, status: 200, data: { projects } }; },
    async postJson(path, body) { posts.push([path, body]); return { ok: true, status: 200, data: { ok: true } }; },
  };
  const list = mountSessionsList({
    container: host, document: doc, api,
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval, now: () => 1_000_000,
  });
  await list.refresh();
  const items = host.querySelectorAll('.ws-sessions-item');
  assert.equal(items.length, 3);
  assert.equal(items[0].classList.contains('is-open'), true);
  assert.equal(items[0].classList.contains('is-active'), true);
  assert.equal(items[0].getAttribute('aria-current'), 'true');
  assert.equal(items[0].querySelector('[data-action="session-attach"]').classList.contains('is-active'), true);
  assert.equal(items[1].classList.contains('is-open'), true);
  assert.equal(items[1].classList.contains('is-active'), false);
  assert.equal(items[2].classList.contains('is-open'), false);
  items[0].querySelector('[data-action="session-attach"]').dispatch('click', { stopPropagation() {} });
  await tick();
  assert.deepEqual(posts, [['/api/tmux/select', { i: 1 }]]);
  list.dispose();
});

test('reattach failures surface the server reason and relative time formats', async () => {
  const res = await reattachSession({ postJson: async () => ({ ok: true, status: 200, data: { ok: false, why: 'tmux not running' } }) }, { rel: 'a', sid: 's', name: 'a' });
  assert.deepEqual(res, { ok: false, message: '未能接入终端：tmux not running' });
  const now = 1_700_000_000_000;
  assert.equal(formatRelativeTime(now / 1000 - 30, now), '1分钟前');
  assert.equal(formatRelativeTime(now / 1000 - 600, now), '10分钟前');
  assert.equal(formatRelativeTime(now / 1000 - 7200, now), '2小时前');
  assert.equal(formatRelativeTime(0, now), '');
});

import { attachEdgeSwipeGuard, attachQuickTooltips, createHorizontalBarWheel } from '../shared/pointer-ui.js';

test('vertical wheel scrolls an overflowing horizontal bar; horizontal gestures and modifiers pass through', () => {
  const doc = createFakeDocument();
  const bar = doc.createElement('nav');
  bar.className = 'ws-strip';
  bar.scrollWidth = 900;
  bar.clientWidth = 300;
  const chip = doc.createElement('button');
  bar.appendChild(chip);
  doc.body.appendChild(bar);
  const wheel = createHorizontalBarWheel({ selector: '.ws-strip', getComputedStyle: () => ({ overflowY: 'visible' }) });
  const ev = (extra) => ({ target: chip, deltaX: 0, deltaY: 30, deltaMode: 0, preventDefault() { this.prevented = true; }, ...extra });
  const e1 = ev();
  assert.equal(wheel(e1), true);
  assert.equal(bar.scrollLeft, 30);
  assert.equal(e1.prevented, true);
  assert.equal(wheel(ev({ deltaX: 50 })), false);
  assert.equal(wheel(ev({ shiftKey: true })), false);
  assert.equal(wheel(ev({ deltaMode: 1, deltaY: 1 })), true);
  assert.equal(bar.scrollLeft, 70);
  bar.scrollWidth = 300;
  assert.equal(wheel(ev()), false, 'a bar that fits is not taken over');
});

test('quick tooltip blanks the native title while hovered and restores it on leave', async () => {
  const doc = createFakeDocument();
  const btn = doc.createElement('button');
  btn.setAttribute('title', 'Upload files');
  doc.body.appendChild(btn);
  const off = attachQuickTooltips({ document: doc, window: { innerWidth: 800, innerHeight: 600, addEventListener() {}, removeEventListener() {} }, delayMs: 0 });
  doc.dispatch('pointerover', { target: btn, pointerType: 'mouse', clientX: 10, clientY: 10 });
  assert.equal(btn.getAttribute('title'), '');
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(doc.getElementById('ws-quick-tip').textContent, 'Upload files');
  doc.dispatch('pointerout', { target: btn, relatedTarget: doc.body });
  assert.equal(btn.getAttribute('title'), 'Upload files');
  doc.dispatch('pointerover', { target: btn, pointerType: 'touch' });
  assert.equal(btn.getAttribute('title'), 'Upload files', 'touch never triggers the tooltip');
  off();
  assert.equal(doc.listenerCount(), 0);
});

test('edge swipe guard prevents single-touch viewport edge swipes while preserving compact buttons and form controls', () => {
  const listeners = new Map();
  const win = {
    innerWidth: 390,
    addEventListener(type, fn, opts) { listeners.set(type, { fn, opts }); },
    removeEventListener(type, fn) { if (listeners.get(type)?.fn === fn) listeners.delete(type); },
  };
  const off = attachEdgeSwipeGuard({ window: win, edgePx: 20 });
  assert.equal(listeners.get('touchstart')?.opts?.passive, false);
  const fire = (x, target, count = 1) => {
    let prevented = false;
    const touches = Array.from({ length: count }, () => ({ clientX: x, clientY: 200 }));
    listeners.get('touchstart').fn({ touches, target, preventDefault() { prevented = true; } });
    return prevented;
  };
  const mk = (match, width = 360) => ({
    closest: (sel) => (match && sel.includes(match) ? { getBoundingClientRect: () => ({ width }) } : null),
  });
  assert.equal(fire(8, mk(null)), true, 'left edge body touch prevented');
  assert.equal(fire(382, mk(null)), true, 'right edge body touch prevented');
  assert.equal(fire(100, mk(null)), false, 'interior touch untouched');
  assert.equal(fire(8, mk(null), 2), false, 'multi-touch untouched');
  assert.equal(fire(8, mk('button', 44)), false, 'compact edge button keeps tap click');
  assert.equal(fire(8, mk('button', 360)), true, 'full-width row edge swipe prevented');
  assert.equal(fire(8, mk('textarea', 360)), false, 'direct input control untouched');
  off();
  assert.equal(listeners.size, 0);
});

import { createUpdateChecker, readAssetVersion, startExitReporter } from '../entries/app-lifecycle.js';

test('update checker compares against the page asset stamp, prompts when busy, reloads when idle', async () => {
  let served = 'v1';
  let busy = true;
  const events = [];
  const api = { getJson: async () => ({ ok: true, status: 200, data: { v: served } }) };
  const doc = { visibilityState: 'visible' };
  const checker = createUpdateChecker({
    api, document: doc, bootVersion: 'v1', isBusy: () => busy,
    onStale: () => events.push('stale'), reload: () => events.push('reload'),
    setRepeat: () => 1, clearRepeat: () => {},
  });
  assert.equal(await checker.check(), 'current');
  served = 'v2';
  assert.equal(await checker.check(), 'prompt');
  assert.equal(await checker.check(), 'prompt');
  assert.deepEqual(events, ['stale'], 'the bar is raised once');
  busy = false;
  assert.equal(await checker.check(), 'reload');
  doc.visibilityState = 'hidden';
  assert.equal(await checker.check(), 'hidden');
  assert.deepEqual(events, ['stale', 'reload']);
  assert.equal(readAssetVersion({ version: '0.1' }), '0.1');
  const unstamped = createUpdateChecker({ api, document: { visibilityState: 'visible' }, isBusy: () => false, reload: () => events.push('bad') });
  assert.equal(await unstamped.check(), 'boot');
});

test('exit reporter reports a stale unclean record once and marks clean on pagehide', () => {
  const store = new Map([['ws:alive:main', JSON.stringify({ kind: 'main', clean: false, last: 1000, beats: 9 })]]);
  const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
  const reports = [];
  const win = { navigator: { userAgent: 'ua' }, innerWidth: 1, innerHeight: 2, listeners: {}, addEventListener(t, f) { this.listeners[t] = f; }, removeEventListener() {} };
  const doc = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };
  const stop = startExitReporter({ storage, document: doc, window: win, report: (b) => reports.push(b), now: () => 31000, setRepeat: () => 1, clearRepeat: () => {} });
  assert.equal(reports.length, 1);
  assert.equal(reports[0].gap, 30);
  assert.equal(JSON.parse(store.get('ws:alive:main')).clean, false);
  win.listeners.pagehide();
  assert.equal(JSON.parse(store.get('ws:alive:main')).clean, true);
  stop();
});

import { createAskPopover, previewRefForRel } from '../shared/ask-pop.js';

test('ask popover keeps the bar when the explainer refuses and hides it on acceptance', async () => {
  const doc = createFakeDocument();
  const notes = [];
  const pop = createAskPopover({ document: doc, window: { innerWidth: 800 }, notify: (m) => notes.push(m) });
  let accept = false;
  const bar = pop.show(100, 100, { onAsk: async () => accept, onCopy: async () => true });
  const ask = bar.querySelector('[data-action="ask-explainer"]');
  ask.dispatch('click');
  await tick();
  assert.equal(pop.element, bar, 'refused hand-off keeps the bar');
  assert.equal(ask.disabled, false);
  accept = true;
  ask.dispatch('click');
  await tick();
  assert.equal(pop.element, null);
  pop.show(1, 1, { onAsk: async () => true, onCopy: async () => false }).querySelector('[data-action="ask-copy"]').dispatch('click');
  await tick();
  assert.deepEqual(notes, ['复制失败']);
  assert.deepEqual(previewRefForRel('a/b.pdf'), { kind: 'workspace_file', rel_path: 'a/b.pdf' });
  for (const bad of ['/etc/x', '~/x', 'a/../b', '']) assert.equal(previewRefForRel(bad), null);
  pop.dispose();
  assert.equal(doc.listenerCount(), 0);
});

const previewTab = (id) => ({ id, rel: `${id}.md`, name: `${id}.md`, rev: 1 });
const previewStat = (ver, meta = null, status = 'ok') => ({ status, ver, meta });

test('accepted watch and refresh snapshots ask the view to poll, but stat results do not', async () => {
  const snapshot = { rev: 2, items: [previewTab('one')] };
  const files = createOpenFilesController({ api: { getJson: async () => ({ ok: true, data: snapshot }) } });
  let signals = 0;
  const unsubscribe = files.onStatNeeded(() => { signals++; });
  assert.equal(files.applyWatchSnapshot({ ...snapshot, rev: 1 }), true);
  assert.equal(await files.refresh(), true);
  assert.equal(files.applyWatchSnapshot({ ...snapshot, rev: 0 }), false);
  await files.checkUpdates(() => ({ states: { one: previewStat('v1') } }));
  assert.equal(signals, 2);
  unsubscribe();
  await files.refresh();
  assert.equal(signals, 2);
});

test('open files seed each inactive tab on its first successful stat without replacing the baseline', async () => {
  const files = createOpenFilesController();
  files.applyWatchSnapshot({ rev: 1, items: ['local', 'cloud', 'missing', 'unknown', 'loading'].map(previewTab) });
  const gate = Promise.withResolvers();
  let loadingId = null;
  const first = files.checkUpdates(() => gate.promise, { loadingId: () => loadingId });
  loadingId = 'loading';
  gate.resolve({ states: {
    local: previewStat('v1', 'm1'), cloud: previewStat(null, 'm1', 'dataless'),
    missing: previewStat(null, null, 'missing'), unknown: previewStat(null, null, 'unknown'),
    loading: previewStat('v1'),
  } });
  assert.equal((await first).ok, true);
  assert.deepEqual(files.state.staleIds, new Set());
  assert.equal(files.state.items.find(({ id }) => id === 'cloud').tag, '云端文件');
  assert.equal(files.state.items.find(({ id }) => id === 'missing').tag, '文件已移走');

  loadingId = null;
  await files.checkUpdates(() => ({ states: {
    local: previewStat('v2', 'm1'), cloud: previewStat(null, 'm2', 'dataless'),
    missing: previewStat('v2'), unknown: previewStat('v2'), loading: previewStat('v2'),
  } }));
  assert.deepEqual(files.state.staleIds, new Set(['local', 'cloud']), 'failed or loading tabs had no baseline yet');
  await files.checkUpdates(() => ({ states: {
    local: previewStat('v3', 'm1'), cloud: previewStat(null, 'm3', 'dataless'),
    missing: previewStat('v3'), unknown: previewStat('v3'), loading: previewStat('v3'),
  } }));
  assert.deepEqual(files.state.staleIds, new Set(['local', 'cloud', 'missing', 'unknown', 'loading']));
  await files.checkUpdates(() => ({ states: { local: previewStat('v2', 'm1') } }));
  assert.ok(files.state.staleIds.has('local'), 'v2 did not replace the first v1 baseline');
  files.setLoadedMetadata('local', { ver: 'v2', meta: 'm1' });
  await files.checkUpdates(() => ({ states: { local: previewStat('v2', 'm1') } }));
  assert.equal(files.state.staleIds.has('local'), false, 'committed content replaces the stat baseline');
});

test('busy open-file checks share exactly one trailing stat and cannot undo a reload', async () => {
  const files = createOpenFilesController();
  const active = previewTab('active');
  const inactive = previewTab('inactive');
  files.applyWatchSnapshot({ rev: 1, items: [active, inactive] });
  files.setCurrent(active);
  files.setLoadedMetadata(active.id, { ver: 'v1' });
  const firstGate = Promise.withResolvers();
  const trailingGate = Promise.withResolvers();
  const calls = [];
  const initial = files.checkUpdates((batch) => { calls.push(batch); return firstGate.promise; });
  const busy = files.checkUpdates(() => { calls.push('superseded callback'); return { states: {} }; });
  const latest = files.checkUpdates((batch) => { calls.push(batch); return trailingGate.promise; });
  const batch = [active, inactive].map(({ id, rel }) => ({ id, rel, abs: false }));
  assert.deepEqual(calls, [batch], 'busy calls do not overlap the current stat');

  files.setLoadedMetadata(active.id, { ver: 'v2' });
  firstGate.resolve({ states: { active: previewStat('v1'), inactive: previewStat('v1') } });
  assert.equal((await initial).ok, true, 'busy requests do not supersede the entire in-flight sample');
  assert.deepEqual(calls, [batch, batch], 'a trailing stat starts without another trigger');
  assert.deepEqual(files.state.staleIds, new Set(), 'the held response cannot undo the newer baseline');

  trailingGate.resolve({ states: { active: previewStat('v3'), inactive: previewStat('v2') } });
  const [busyResult, latestResult] = await Promise.all([busy, latest]);
  assert.equal(busyResult, latestResult, 'both callers observe the trailing result');
  assert.equal(latestResult.states.active.ver, 'v3');
  assert.deepEqual(files.state.staleIds, new Set(['active', 'inactive']), 'the first poll still seeded the inactive tab');
  assert.deepEqual(calls, [batch, batch]);
});

test('a superseded open-file stat cannot seed a baseline or drop the queued new snapshot', async () => {
  const files = createOpenFilesController();
  const kept = previewTab('kept');
  files.applyWatchSnapshot({ rev: 1, items: [kept, previewTab('closed')] });
  const gate = Promise.withResolvers();
  const initial = files.checkUpdates(() => gate.promise);
  files.applyWatchSnapshot({ rev: 2, items: [kept, previewTab('new')] });
  const queued = files.checkUpdates((batch) => {
    assert.deepEqual(batch.map(({ id }) => id), ['kept', 'new']);
    return { states: { kept: previewStat('v2'), new: previewStat('v2') } };
  }, { loadingId: 'new' });
  gate.resolve({ states: { kept: previewStat('v1'), closed: previewStat('v1') } });
  assert.deepEqual(await initial, { ok: false, reason: 'superseded' });
  assert.equal((await queued).ok, true);
  assert.deepEqual(files.state.staleIds, new Set(), 'v1 was never installed for the kept tab');
  await files.checkUpdates(() => ({ states: { kept: previewStat('v3'), new: previewStat('v3') } }));
  assert.deepEqual(files.state.staleIds, new Set(['kept']), 'new had no baseline while loading');
});

test('a rejected open-file stat still hands off to the queued poll', async () => {
  const files = createOpenFilesController();
  files.applyWatchSnapshot({ rev: 1, items: [previewTab('local')] });
  const gate = Promise.withResolvers();
  const initial = files.checkUpdates(() => gate.promise);
  const queued = files.checkUpdates(() => ({ states: { local: previewStat('v1') } }));
  const rejected = assert.rejects(initial, /stat failed/);
  gate.reject(new Error('stat failed'));
  await rejected;
  assert.equal((await queued).states.local.ver, 'v1');
});
