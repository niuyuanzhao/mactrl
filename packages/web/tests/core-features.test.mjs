import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createTerminalSession } from '../terminal/session.js';
import { createReadModeFocusGuard, dumpScreen, parseOsc52 } from '../terminal/input.js';
import { createFileBrowser } from '../files/browser.js';
import { pvDir, pvShortDir } from '../preview/open-files.js';
import { createPreviewReloadController } from '../preview/reload.js';

const reply = (data) => ({ ok: true, data });

function terminals(options = {}) {
  const sockets = [];
  const session = createTerminalSession({
    wsUrl: '/ws?pane=main',
    socketFactory(url) {
      const socket = { url, close() { this.closed = true; } };
      sockets.push(socket);
      return socket;
    },
    ...options,
  });
  return { session, sockets };
}

test('detached terminal never constructs a socket, even on explicit request', () => {
  const { session, sockets } = terminals({ isDetachedSurface: true });
  for (const opts of [{}, { passive: true }, { explicitGesture: true }]) {
    assert.deepEqual(session.connect(opts), { ok: false, reason: 'detached_surface' });
  }
  assert.equal(sockets.length, 0);
  assert.equal(session.shouldAutoReload(), false);
});

test('passive and hidden terminal attempts never claim an active lease', () => {
  for (const [visible, opts] of [[true, { passive: true }], [false, {}]]) {
    const { session, sockets } = terminals({ isVisible: () => visible });
    assert.deepEqual(session.connect(opts), { ok: true });
    assert.equal(sockets[0].url, '/ws?pane=main&passive=1');
    if (!visible) assert.equal(session.shouldAutoReload(), false);
  }
});

test('passive URL and admission survive reconnects until an explicit active reclaim', () => {
  const { session, sockets } = terminals({ wsUrl: '/ws?passive=1&pane=main' });
  for (const opts of [undefined, undefined, { passive: false }, { explicitGesture: true },
    { passive: true, explicitGesture: true }]) {
    assert.equal(session.connect(opts).ok, true);
    assert.equal(sockets.at(-1).url, '/ws?passive=1&pane=main');
    sockets.at(-1).onopen();
    sockets.at(-1).onclose({ code: 1006 });
  }
  assert.equal(session.connect({ passive: false, explicitGesture: true }).ok, true);
  assert.equal(sockets.at(-1).url, '/ws?pane=main');
  sockets.at(-1).onclose({ code: 1006 });
  assert.equal(session.connect().ok, true);
  assert.equal(sockets.at(-1).url, '/ws?pane=main');

  let visible = false;
  const hidden = terminals({ isVisible: () => visible });
  hidden.session.connect();
  hidden.sockets[0].onclose({ code: 1006 });
  visible = true;
  hidden.session.connect();
  assert.equal(hidden.sockets[1].url, '/ws?pane=main&passive=1');
});

test('terminal admits one connection across visibility and socket factory re-entry and releases on throw', () => {
  let calls = 0;
  let fail = 'visibility';
  const expectBusy = () => assert.deepEqual(session.connect(), { ok: false, reason: 'already_connected' });
  const session = createTerminalSession({
    isVisible() {
      expectBusy();
      if (fail === 'visibility') throw new Error('visibility failed');
      return true;
    },
    socketFactory() {
      expectBusy();
      calls++;
      if (fail === 'factory') throw new Error('factory failed');
      return { close() {} };
    },
  });
  assert.throws(() => session.connect(), /visibility failed/);
  assert.equal(calls, 0);
  fail = 'factory';
  assert.throws(() => session.connect(), /factory failed/);
  assert.equal(calls, 1);
  fail = null;
  assert.equal(session.connect().ok, true);
  assert.equal(calls, 2);
  assert.equal(session.state.generation, 1);
});

test('eviction is latched until a deliberate active reconnect; stale sockets cannot publish', () => {
  const output = [];
  const { session, sockets } = terminals({ onData: (data) => output.push(data) });
  session.connect({ passive: true });
  const [old] = sockets;
  old.onopen();
  assert.equal(session.state.status, 'open');
  assert.equal(session.connect().reason, 'already_connected');
  old.onmessage({ data: '["stdout","before"]' });
  old.onclose({ code: 4409 });
  assert.equal(session.state.termEvicted, true);
  assert.equal(session.shouldAutoReload(), false);
  assert.equal(session.connect().reason, 'evicted');
  assert.equal(session.connect({ passive: true, explicitGesture: 1 }).reason, 'evicted');
  assert.equal(sockets.length, 1);
  assert.equal(session.connect({ explicitGesture: true, passive: true }).reason, 'evicted');
  assert.equal(session.connect({ explicitGesture: true, passive: false }).ok, true);
  assert.equal(sockets[1].url, '/ws?pane=main');
  assert.equal(session.state.termEvicted, false);
  assert.equal(session.shouldAutoReload(), true);
  old.onclose({ code: 4409 });
  old.onmessage({ data: '["stdout","retired"]' });
  old.onmessage({ data: '["disconnect"]' });
  assert.equal(session.state.ptyDead, false);
  assert.equal(session.state.termEvicted, false);
  sockets[1].onmessage({ data: 'after' });
  assert.deepEqual(output, ['before', 'after']);
  assert.equal(session.disconnect(), true);
  assert.equal(sockets[1].closed, true);
});

test('auth expiry and PTY EOF do not enter the transport retry path', () => {
  let auth = 0;
  const authCase = terminals({ onAuthExpired: () => auth++ });
  authCase.session.connect();
  const [socket] = authCase.sockets;
  socket.onclose({ code: 4401 });
  socket.onclose({ code: 4401 });
  assert.equal(auth, 1);
  assert.equal(authCase.session.state.authExpired, true);
  assert.equal(authCase.session.shouldAutoReload(), false);
  assert.equal(authCase.session.connect({ explicitGesture: true }).reason, 'auth_expired');
  assert.equal(authCase.sockets.length, 1);
  const output = [];
  const eof = terminals({ onData: (data) => output.push(data) });
  eof.session.connect();
  const plain = ['disconnect', '"disconnect"', '["disconnect",0]', '{"kind":"disconnect"}',
    '{"type":"disconnect","data":"not a control frame"}'];
  for (const data of plain) {
    eof.sockets[0].onmessage({ data });
    assert.equal(eof.session.state.ptyDead, false);
  }
  eof.sockets[0].onmessage({ data: '{"type":"disconnect"}' });
  assert.deepEqual(output, plain);
  eof.sockets[0].onclose({ code: 1006 });
  assert.equal(eof.session.state.ptyDead, true);
  assert.equal(eof.session.shouldAutoReload(), false);
  assert.equal(eof.session.connect().reason, 'pty_dead');
});

test('only confirmed pre-open handshake auth failures latch 1006; stale checks cannot expire replacements', async () => {
  const methods = [
    [false, { kind: 'auth', status: 401 }, true],
    [false, { status: 401 }, true],
    [false, { kind: 'auth', status: 403 }, false],
    [false, { kind: 'network', status: 0 }, false],
    [false, new Error('Probe failed'), false],
    [true, { kind: 'auth', status: 401 }, false],
  ];
  for (const [opened, result, expired] of methods) {
    let verifies = 0, notifications = 0;
    const { session, sockets } = terminals({
      async verifyAuth() { verifies++; if (result instanceof Error) throw result; return result; },
      onAuthExpired: () => notifications++,
    });
    session.connect();
    if (opened) sockets[0].onopen();
    await sockets[0].onclose({ code: 1006 });
    await sockets[0].onclose({ code: 1006 });
    assert.equal(verifies, opened ? 0 : 1);
    assert.equal(notifications, Number(expired));
    assert.equal(session.state.authExpired, expired);
    assert.equal(session.shouldAutoReload(), !expired);
    assert.equal(session.connect().ok, !expired);
  }

  const probe = Promise.withResolvers();
  const { session, sockets } = terminals({ verifyAuth: () => probe.promise });
  session.connect();
  const closing = sockets[0].onclose({ code: 1006 });
  assert.equal(session.connect().ok, true);
  sockets[1].onopen();
  probe.resolve({ status: 401 });
  await closing;
  assert.equal(session.state.status, 'open');
  assert.equal(session.state.authExpired, false);
});

test('G41 reads the active xterm scrollback and skips missing lines', () => {
  const seen = [];
  const lines = ['scrollback', null, 'viewport'].map((text) => text && {
    translateToString(trim) { seen.push(trim); return text; },
  });
  const term = { buffer: { active: { length: lines.length, getLine: (index) => lines[index] } } };
  assert.equal(dumpScreen(term), 'scrollback\nviewport');
  assert.deepEqual(seen, [true, true]);
  assert.equal(dumpScreen(null), '');
  assert.equal(dumpScreen({ get buffer() { throw new Error('Unavailable'); } }), '');
});

test('OSC 52 accepts bounded UTF-8 writes only', () => {
  const encoded = Buffer.from('café').toString('base64');
  assert.deepEqual(parseOsc52(`c;${encoded}`), { ok: true, text: 'café', reason: null });
  assert.equal(parseOsc52(encoded.replace(/=+$/, '')).text, 'café');
  assert.equal(parseOsc52('?').reason, 'read_query');
  assert.equal(parseOsc52('c;?').reason, 'read_query');
  for (const bad of ['a', 'YQ=Z', 'YQ =', 'YR==']) assert.equal(parseOsc52(bad).reason, 'invalid_base64');
  assert.equal(parseOsc52('/w==').reason, 'invalid_utf8');
  for (const selector of ['c\t', 'c ', 'x', '8', 'c\n', '\x00c']) {
    assert.equal(parseOsc52(`${selector};${encoded}`).reason, 'invalid_selector', JSON.stringify(selector));
  }
  for (const code of [...Array(32).keys(), 127].filter((n) => ![9, 10, 13].includes(n))) {
    const data = Buffer.from([65, code, 66]).toString('base64');
    assert.equal(parseOsc52(`c;${data}`).reason, 'invalid_control', `code ${code}`);
  }
  const multiline = 'one\n\ttwo\r\nthree';
  assert.deepEqual(parseOsc52(`cps01234567;${Buffer.from(multiline).toString('base64')}`),
    { ok: true, text: multiline, reason: null });
  const cap = 1024 * 1024;
  assert.equal(parseOsc52(Buffer.alloc(cap, 65).toString('base64')).text.length, cap);
  assert.equal(parseOsc52(Buffer.alloc(cap + 1).toString('base64')).reason, 'too_large');
});

test('all textareas become read-only before the first blur; restore is explicit', () => {
  const order = [];
  const textareas = ['main', 'shell', 'existing'].map((id) => ({
    locked: id === 'existing',
    get readOnly() { return this.locked; },
    set readOnly(value) { this.locked = value; order.push(`${id}:${value}`); },
    blur() { assert.ok(textareas.every((target) => target.readOnly)); order.push(`${id}:blur`); },
    focus() { assert.fail('Focus must be user-owned'); },
  }));
  const guard = createReadModeFocusGuard({ textareas, clearSelection: () => order.push('clear') });
  guard.enterReadMode();
  guard.leaveReadMode();
  assert.ok(textareas.every((target) => target.readOnly));
  guard.leaveReadMode({ restoreWritable: true });
  assert.equal(textareas[2].readOnly, true);
  assert.deepEqual(order, ['main:true', 'shell:true', 'existing:true', 'main:blur', 'shell:blur', 'existing:blur',
    'clear', 'clear', 'main:false', 'shell:false']);
});

test('directory loads abort and fence old responses; a failure keeps the current listing', async () => {
  const requests = [];
  const changes = [];
  const browser = createFileBrowser({
    api: { getJson: (url, { signal }) => new Promise((resolve) => requests.push({ url, signal, resolve })) },
    onStateChange: (state) => changes.push(state),
  });
  const old = browser.loadDir('old');
  const current = browser.loadDir('new & recent', { sort: 'size' });
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests[1].signal.aborted, false);
  assert.equal(requests[1].url, '/api/files?rel=new+%26+recent&sort=size');
  const items = [{ name: 'subdir', dir: true, size: 0 }, { name: 'large', size: 5 }, { name: 'small', size: 2 }];
  requests[1].resolve(reply({ items }));
  assert.equal((await current).ok, true);
  requests[0].resolve(reply({ items: [{ name: 'old' }] }));
  assert.equal((await old).reason, 'superseded');
  assert.deepEqual(browser.state.items.map(({ name }) => name), ['subdir', 'large', 'small']);
  const failed = browser.loadDir('missing');
  requests[2].resolve({ ok: false, error: 'Not found.' });
  assert.equal((await failed).ok, false);
  assert.equal(browser.state.relPath, 'new & recent');
  assert.equal(browser.state.loading, false);
  assert.equal(browser.state.error, 'Not found.');
  assert.equal(changes.some((state) => state.relPath === 'old'), false);
});

test('directory preserves server nanosecond order and rejects malformed rows without publishing', async () => {
  const url = [];
  let items = JSON.parse('[{"name":"z","mtime_ns":1700000000000000001},{"name":"a","mtime_ns":1700000000000000000}]');
  assert.equal(items[0].mtime_ns, items[1].mtime_ns, 'fixture loses precision in JavaScript');
  const browser = createFileBrowser({ api: { async getJson(path) { url.push(path); return reply({ items }); } } });
  assert.equal((await browser.loadDir('verified', { sort: 'mtime' })).ok, true);
  assert.equal(url[0], '/api/files?rel=verified&sort=mtime');
  const committed = browser.state.items;
  assert.deepEqual(committed.map(({ name }) => name), ['z', 'a']);
  for (const row of [null, [], {}, { name: 42 }, Object.create({ name: 'inherited' })]) {
    items = [row];
    assert.equal((await browser.loadDir('malformed')).reason, 'invalid_directory_response');
    assert.equal(browser.state.items, committed);
    assert.equal(browser.state.relPath, 'verified');
    assert.equal(browser.state.loading, false);
  }
});

test('stat batching sends only metadata requests (uploads stream through files/actions.js)', async () => {
  const calls = [{ url: 'placeholder' }];
  const api = createApiClient({ async fetchImpl(url, options) {
    calls.push({ url, ...options });
    const { items } = JSON.parse(options.body);
    return Response.json({ at: 42, states: Object.fromEntries(items.map(({ id }) => [id, { status: 'dataless' }])) });
  } });
  const browser = createFileBrowser({ api });
  assert.equal('uploadFile' in browser, false);
  const items = Array.from({ length: 129 }, (_, id) => ({ id: String(id), rel: `dir/${id}` }));
  const stat = await browser.statBatch(items);
  assert.equal(stat.ok, true);
  assert.equal(Object.keys(stat.states).length, 129);
  assert.deepEqual(calls.slice(1).map(({ url, method, body }) => [url, method, JSON.parse(body).items.length]),
    [64, 64, 1].map((size) => ['/api/preview/stat', 'POST', size]));
  assert.equal((await browser.statBatch([])).ok, true);
  assert.equal(calls.length, 4);
});

test('preview directory labels handle roots, trailing slashes, and truncation', () => {
  for (const [path, dir, short = dir, max] of [
    ['', '.'], ['/', '/'], ['docs/', 'docs'], ['abs:/docs/', '/docs'], ['abs:/document.txt', '/'], ['document.txt', '.'],
    ['root/one-long-directory/another-long-directory/end/document.txt', 'root/one-long-directory/another-long-directory/end', 'root/…/end'],
    ['x/abcdefghij/file', 'x/abcdefghij', '…fghij', 6],
  ]) {
    assert.equal(pvDir(path), dir, path);
    assert.equal(pvShortDir(path, max), short, path);
  }
});

test('preview reload validates tokens and generation, preserves the active anchor, and disposes staging', async () => {
  const commits = [];
  const disposals = [];
  let purges = 0;
  const controller = createPreviewReloadController({
    onCommit: (artifact) => { commits.push(artifact); }, onDispose: (artifact) => disposals.push(artifact),
  });
  const first = await controller.reload({ version: 'v1', metadata: 'm1',
    prepare: ({ generation }) => ({ generation, version: 'v1', metadata: 'm1', anchor: { page: 4 } }),
    purge: () => purges++,
  });
  assert.equal(first.status, 'committed');
  for (const mismatch of [{ metadata: 'old' }, { version: 'old' }, { generation: 1 }]) {
    const result = await controller.reload({ version: 'v2', metadata: 'm2',
      prepare: ({ generation, previous }) => {
        assert.equal(previous, first.value);
        return { generation, version: 'v2', metadata: 'm2', ...mismatch };
      },
      purge: () => purges++,
    });
    assert.equal(result.status, 'rejected');
    assert.equal(controller.active, first.value);
    assert.deepEqual(controller.active.anchor, { page: 4 });
  }
  const partial = {};
  const failure = await controller.reload({ version: 'v2', metadata: 'm2', prepare({ stage }) {
    stage(partial);
    throw new Error('Read failed.');
  } });
  assert.equal(failure.status, 'failed');
  assert.match(failure.error.message, /Read failed/);
  const reuseActive = await controller.reload({ version: 'v2', metadata: 'm2', prepare: ({ previous }) => previous });
  assert.equal(reuseActive.status, 'failed');
  assert.equal(controller.active, first.value);
  assert.equal(disposals.length, 4);
  assert.equal(disposals.at(-1), partial);
  assert.deepEqual(commits, [first.value]);
  assert.equal(purges, 0);
});

test('a late preview candidate cannot attach after a newer commit', async () => {
  const late = Promise.withResolvers();
  const disposed = [];
  const controller = createPreviewReloadController({ onDispose: (artifact) => disposed.push(artifact) });
  const request = (version, prepare) => controller.reload({ version, metadata: version, prepare });
  const old = request('old', () => late.promise);
  const fresh = await request('new', ({ generation }) => ({ generation, version: 'new', metadata: 'new' }));
  const oldArtifact = { generation: 1, version: 'old', metadata: 'old' };
  late.resolve(oldArtifact);
  assert.equal((await old).status, 'superseded');
  assert.equal(controller.active, fresh.value);
  assert.deepEqual(disposed, [oldArtifact]);
});

test('preview preflight supersedes staging before its open response; cancel fences the pending POST', async () => {
  const oldLoad = Promise.withResolvers(), newOpen = Promise.withResolvers();
  const commits = [], disposed = [];
  const controller = createPreviewReloadController({ onCommit: (a) => commits.push(a.version), onDispose: (a) => disposed.push(a.version) });
  const request = (version, opts = {}) => controller.openOrReload({ version, metadata: version,
    prepare: ({ generation }) => ({ version, metadata: version, generation }), ...opts });
  const a = await request('a');
  const b = request('b', { prepare: async ({ generation }) => ({ version: 'b', metadata: 'b', generation, ...await oldLoad.promise }) });
  const c = request('c', { beforePrepare: () => newOpen.promise, prepare: () => assert.fail('c must not stage after cancellation') });
  oldLoad.resolve();
  assert.equal((await b).status, 'superseded');
  assert.equal(controller.active, a.value, 'b must not commit while c waits for the open POST');
  assert.deepEqual(disposed, ['b']);
  controller.cancel();
  newOpen.resolve();
  assert.equal((await c).status, 'aborted');
  assert.equal(controller.active, a.value);
  assert.deepEqual(commits, ['a']);
});

test('a superseded prepare cannot dispose a newer incumbent it returns late', async () => {
  const late = Promise.withResolvers();
  const disposed = [];
  const controller = createPreviewReloadController({ onDispose: (artifact) => disposed.push(artifact) });
  const old = controller.reload({ version: 'old', metadata: 'old', prepare: () => late.promise });
  const fresh = await controller.reload({ version: 'new', metadata: 'new',
    prepare: ({ generation }) => ({ generation, version: 'new', metadata: 'new' }) });
  assert.equal(fresh.status, 'committed');
  late.resolve(fresh.value);
  assert.equal((await old).status, 'superseded');
  assert.equal(controller.active, fresh.value);
  assert.deepEqual(disposed, []);
});
